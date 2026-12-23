"""Single-use phase attempt receipts, published only under the runtime UID guard.

These receipts are historical evidence, never live admission or retry authority.
The started marker remains immutable, including when completion syncing fails.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
from uuid import UUID, uuid4

from input.configuration.runtime_receipt import canonical_json, decode_json, write_private_receipt
from input.configuration.resolved_lock import PreparedLock
from modules.infrastructure.qemu.deployment_state import DeploymentState, state_bytes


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


def _started_bytes(prepared, deployment_id, attempt_id, predecessor_lock, predecessor_state):
    phase, = prepared.experiment.run.targets
    return canonical_json({
        "kind": "ContinuumPhaseAttempt", "schema_version": 1, "status": "started",
        "attempt_id": attempt_id, "deployment_id": deployment_id,
        "phase": phase, "resume_fingerprint": prepared.resume_fingerprint,
        "predecessor_lock_sha256": _sha(predecessor_lock),
        "predecessor_state_sha256": _sha(predecessor_state),
        "intended_lock_sha256": _sha(prepared.serialized),
        "same_source_revision": "operator-precondition",
    }) + b"\n"


def _completed_bytes(prepared, deployment_id, started, state_sha256):
    phase, = prepared.experiment.run.targets
    return canonical_json({
        "kind": "ContinuumPhaseAttemptCompletion", "schema_version": 1,
        "status": "completed", "started_sha256": _sha(started),
        "deployment_id": deployment_id, "phase": phase,
        "resume_fingerprint": prepared.resume_fingerprint,
        "lock_sha256": _sha(prepared.serialized), "state_sha256": state_sha256,
    }) + b"\n"


def read_attempt(started_path, completed_path, prepared, *, deployment_id,
                 predecessor_lock, predecessor_state, completed_state) -> tuple[bytes, bytes]:
    """Verify the transition. The benchmark bundle records the final state by digest."""
    started = _private_bytes(started_path)
    completed = _private_bytes(completed_path)
    record = decode_json(started)
    attempt_id = record.get("attempt_id") if isinstance(record, dict) else None
    if not isinstance(attempt_id, str) or str(UUID(attempt_id)) != attempt_id:
        raise ValueError("invalid phase attempt ID")
    if started != _started_bytes(
        prepared, deployment_id, attempt_id, predecessor_lock, predecessor_state,
    ):
        raise ValueError("guarded phase attempt differs")

    if prepared.experiment.run.targets == ("software",) and completed_state is not None:
        digest = _sha(completed_state)
    elif prepared.experiment.run.targets == ("benchmark",) and completed_state is None:
        record = decode_json(completed)
        digest = record.get("state_sha256") if isinstance(record, dict) else None
        if not isinstance(digest, str) or not re.fullmatch("sha256:[0-9a-f]{64}", digest):
            raise ValueError("invalid benchmark state digest")
    else:
        raise ValueError("unexpected phase or missing software state")
    if completed != _completed_bytes(prepared, deployment_id, started, digest):
        raise ValueError("guarded phase completion differs")
    return started, completed


def begin_attempt(
    experiment, prepared, state, directory: Path, *, predecessor_lock: bytes,
) -> PhaseAttempt:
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
    if lock != predecessor_lock:
        raise ValueError("attempt predecessor lock changed since retained admission")
    if state_raw != state_bytes(state):
        raise ValueError("attempt predecessor state changed since retained admission")
    write_private_receipt(directory / "predecessor_lock.json", lock, "predecessor lock")
    write_private_receipt(directory / "predecessor_state.json", state_raw, "predecessor state")
    if lock != _private_bytes(root / "experiment_lock.json") or state_raw != _private_bytes(
        root / "state.json"
    ):
        raise ValueError("attempt predecessor changed while preserving evidence")
    raw = _started_bytes(prepared, state.deployment_id, str(uuid4()), lock, state_raw)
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
    if lock != prepared.serialized or state_raw != state_bytes(state):
        raise ValueError("attempt completion lock or state changed")
    path = root / ("phase_attempt_completed.json" if attempt.phase == "software"
                   else "benchmark_attempt_completed.json")
    if os.path.lexists(path):
        raise ValueError("phase attempt already has a completion receipt")
    raw = _completed_bytes(prepared, attempt.deployment_id, attempt.serialized, _sha(state_raw))
    write_private_receipt(path, raw, "completed phase attempt")
    return path
