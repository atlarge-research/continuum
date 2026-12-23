"""Private, single-use retained phase attempts; no live host calls."""

from dataclasses import replace
import unittest
from unittest.mock import patch

from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import ReceiptDurabilityError
from modules.infrastructure.qemu import phase_attempt
from modules.infrastructure.qemu.deployment_state import advance_state, write_state
from tests.unit import test_qemu_runtime


class PhaseAttemptTests(test_qemu_runtime.RetainedPhaseCase):
    """Exercise phase publication without setting up host access."""

    def setUp(self):
        super().setUp()
        self.owners, self.allocations = self.deployment.owners, self.deployment.allocations
        self.directory = self.base.parent / "evidence"
        self.directory.mkdir(mode=0o700)
        self.prepared = prepare_lock(self.experiment)
        self.predecessor_lock = self.lock_path.read_bytes()

    def begin(self):
        return phase_attempt.begin_attempt(
            self.experiment, self.prepared, self.state, self.directory,
            predecessor_lock=self.predecessor_lock,
        )

    def test_benchmark_uses_separate_single_use_markers(self):
        software_attempt = self.begin()
        software = self.publish_software()
        phase_attempt.complete_attempt(software_attempt, self.prepared, software)
        old_started = software_attempt.path.read_bytes()
        old_completed = (software_attempt.path.parent / "phase_attempt_completed.json").read_bytes()
        experiment = replace(self.experiment, run=replace(
            self.experiment.run, targets=("benchmark",), required_prior_phase="software",
        ))
        prepared = prepare_lock(experiment)
        directory = self.directory / "benchmark"
        directory.mkdir()
        attempt = phase_attempt.begin_attempt(
            experiment, prepared, software, directory, predecessor_lock=self.prepared.serialized,
        )
        self.assertEqual(attempt.path.name, "benchmark_attempt.json")
        benchmark = advance_state(software, experiment, prepared, self.owners,
                                  self.allocations, "benchmark", software.created_at)
        write_state(experiment, prepared, self.owners, self.allocations, benchmark)
        self.lock_path.write_bytes(prepared.serialized)
        completed = phase_attempt.complete_attempt(attempt, prepared, benchmark)
        self.assertEqual(completed.name, "benchmark_attempt_completed.json")
        self.assertEqual(software_attempt.path.read_bytes(), old_started)
        self.assertEqual((software_attempt.path.parent / "phase_attempt_completed.json").read_bytes(),
                         old_completed)
        with self.assertRaisesRegex(ValueError, "attempt"):
            phase_attempt.begin_attempt(
                experiment, prepared, software, directory,
                predecessor_lock=self.prepared.serialized,
            )

    def test_preserves_exact_predecessors_and_blocks_replay(self):
        lock = self.lock_path.read_bytes()
        state = (self.base / ".continuum/state.json").read_bytes()
        attempt = self.begin()
        self.assertEqual((self.directory / "predecessor_lock.json").read_bytes(), lock)
        self.assertEqual((self.directory / "predecessor_state.json").read_bytes(), state)
        self.assertEqual(attempt.phase, "software")
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.begin()
        self.assertEqual(attempt.path.stat().st_mode & 0o777, 0o600)

    def test_reordered_guest_snapshot_cannot_arm_software(self):
        """Do not reorder the supplied bindings when matching the admitted state."""
        changed = replace(self.state, guests=tuple(reversed(self.state.guests)))
        with self.assertRaisesRegex(ValueError, "predecessor state changed"):
            phase_attempt.begin_attempt(
                self.experiment, self.prepared, changed, self.directory,
                predecessor_lock=self.predecessor_lock,
            )
        self.assertFalse((self.base / ".continuum/phase_attempt.json").exists())

    def test_rejects_foreign_prepared_and_symlink_receipt(self):
        with self.assertRaisesRegex(ValueError, "prepared"):
            phase_attempt.begin_attempt(
                replace(self.experiment), self.prepared, self.state, self.directory,
                predecessor_lock=self.predecessor_lock,
            )
        target = self.lock_path.with_suffix(".saved")
        self.lock_path.rename(target)
        self.lock_path.symlink_to(target)
        with self.assertRaises((ValueError, OSError)):
            self.begin()
        self.assertFalse((self.base / ".continuum/phase_attempt.json").exists())

    def test_only_matching_success_can_complete_and_started_is_immutable(self):
        attempt = self.begin()
        started = attempt.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "software"):
            phase_attempt.complete_attempt(attempt, self.prepared, self.state)
        self.assertEqual(attempt.path.read_bytes(), started)

    def test_corrupt_existing_marker_fails_closed(self):
        marker = self.base / ".continuum/phase_attempt.json"
        marker.write_text("{broken", encoding="utf-8")
        marker.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.begin()

    def publish_software(self):
        state = advance_state(
            self.state, self.experiment, self.prepared, self.owners, self.allocations,
            "software", self.state.created_at,
        )
        write_state(self.experiment, self.prepared, self.owners, self.allocations, state)
        self.lock_path.write_bytes(self.prepared.serialized)
        return state

    def test_completion_binds_exact_success_and_never_replaces_started(self):
        attempt = self.begin()
        started = attempt.path.read_bytes()
        state = self.publish_software()
        completed = phase_attempt.complete_attempt(attempt, self.prepared, state)
        self.assertTrue(completed.is_file())
        self.assertEqual(attempt.path.read_bytes(), started)
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.begin()

    def test_completion_sync_uncertainty_always_preserves_started_marker(self):
        attempt = self.begin()
        started = attempt.path.read_bytes()
        state = self.publish_software()
        publish = phase_attempt.write_private_receipt

        def uncertain(*args):
            publish(*args)
            raise ReceiptDurabilityError("completion directory sync uncertain")

        with patch.object(phase_attempt, "write_private_receipt", side_effect=uncertain):
            with self.assertRaises(ReceiptDurabilityError):
                phase_attempt.complete_attempt(attempt, self.prepared, state)
        self.assertEqual(attempt.path.read_bytes(), started)
        with self.assertRaisesRegex(ValueError, "attempt"):
            self.begin()

    def test_changed_state_or_started_bytes_cannot_complete(self):
        attempt = self.begin()
        state = self.publish_software()
        with self.assertRaisesRegex(ValueError, "software"):
            phase_attempt.complete_attempt(
                attempt, self.prepared, replace(state, guests=tuple(reversed(state.guests))),
            )
        attempt.path.write_bytes(b"{}\n")
        with self.assertRaisesRegex(ValueError, "changed"):
            phase_attempt.complete_attempt(attempt, self.prepared, state)


if __name__ == "__main__":
    unittest.main()
