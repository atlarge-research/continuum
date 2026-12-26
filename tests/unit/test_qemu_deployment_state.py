"""Offline tests for typed QEMU deployment receipts."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import ReceiptDurabilityError
from modules.infrastructure.qemu.deployment_state import (
    GuestAllocation,
    GuestBinding,
    OwnerWorkspace,
    advance_state,
    load_resume_state,
    record_infrastructure,
    state_file_path,
    write_state,
)

_ROOT = Path(__file__).resolve().parents[2]
_CASE = _ROOT / "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"
_NOW = datetime(2026, 11, 7, 18, tzinfo=timezone.utc)
_DEPLOYMENT = str(UUID(int=100))


class DeploymentStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "experiment.yaml"
        self.environment_path = self.root / "environment.yaml"
        self.source = yaml.safe_load(_CASE.read_bytes())
        self.source["use"]["environment"] = "environment.yaml"
        self.environment = {
            "schema_version": 1,
            "kind": "ContinuumEnvironment",
            "provider": {"name": "qemu", "config": {"base_path": str(self.root / "controller")}},
        }
        self.experiment = self.resolve()
        self.prepared = prepare_lock(self.experiment)
        self.owners = (
            OwnerWorkspace("controller", "runner", self.root / "controller"),
            OwnerWorkspace("worker", "runner", Path("/remote/worker")),
        )
        guests = []
        allocations = []
        for vm in self.experiment.infrastructure.resources:
            owner = self.owners[vm.vm_id % 2]
            name = f"{vm.tier}{vm.vm_id}_runner"
            image_dir = owner.workspace / ".continuum/images"
            address = f"192.168.100.{vm.vm_id + 1}"
            allocations.append(GuestAllocation(vm.vm_id, owner.owner_id, name, address))
            guests.append(GuestBinding(
                vm.vm_id, owner.owner_id, owner.login, name, str(UUID(int=vm.vm_id)),
                address, image_dir / f"{name}.qcow2",
                image_dir / f"user_data_{name}.img",
            ))
        self.guests = tuple(guests)
        self.allocations = tuple(allocations)

    def resolve(self):
        self.path.write_text(yaml.safe_dump(self.source), encoding="utf-8")
        self.environment_path.write_text(yaml.safe_dump(self.environment), encoding="utf-8")
        return resolve_experiment(self.path)

    def record(self, guests=None):
        return record_infrastructure(
            self.experiment, self.prepared, self.owners, self.allocations, _DEPLOYMENT,
            self.guests if guests is None else guests, _NOW,
        )

    def write(self, state):
        return write_state(self.experiment, self.prepared, self.owners, self.allocations, state)

    def advance(self, state, phase, now=_NOW):
        return advance_state(
            state, self.experiment, self.prepared, self.owners, self.allocations, phase, now
        )

    def load(self, experiment):
        return load_resume_state(experiment, prepare_lock(experiment), self.owners, self.allocations)

    def test_retained_software_replay_preserves_exact_guests_without_live_disks(self):
        original = self.record(tuple(reversed(self.guests)))
        path = self.write(original)
        self.assertEqual(path, self.root / "controller/.continuum/state.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(original.guests, self.guests)
        self.source["run"]["targets"] = ["software", "benchmark"]
        resume = self.resolve()
        replay = self.load(resume)
        self.assertEqual(replay, original)
        self.assertTrue(all(not guest.overlay_path.exists() for guest in replay.guests))

    def test_resume_requires_the_supported_integer_schema_version(self):
        """A valid deployment still needs an exact, typed receipt version."""
        path = self.write(self.record())
        document = json.loads(path.read_bytes())
        version = document.pop("schema_version")
        self.source["run"]["targets"] = ["software", "benchmark"]
        resume = self.resolve()
        for value in (None, str(version), True, float(version), version + 1):
            with self.subTest(value=value):
                invalid = dict(document, schema_version=value)
                path.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "schema_version"):
                    self.load(resume)
        path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "schema_version"):
            self.load(resume)

    def test_transitions_only_advance_once_in_order_and_keep_guest_identity(self):
        initial = self.record()
        self.write(initial)
        self.source["run"]["targets"] = ["benchmark"]
        resume = self.resolve()
        with self.assertRaisesRegex(ValueError, "phase"):
            self.load(resume)
        for phase in ("infrastructure", "benchmark"):
            with self.assertRaisesRegex(ValueError, "next"):
                self.advance(initial, phase)
        software = self.advance(initial, "software")
        self.assertEqual(software.guests, initial.guests)
        self.assertEqual(software.deployment_id, initial.deployment_id)
        self.write(software)
        benchmark = self.advance(software, "benchmark")
        self.write(benchmark)
        with self.assertRaisesRegex(ValueError, "phase"):
            self.load(resume)

    def test_rejects_unrelated_prepared_lock(self):
        unrelated = self.resolve()
        with self.assertRaisesRegex(ValueError, "prepared lock"):
            record_infrastructure(
                self.experiment, prepare_lock(unrelated), self.owners, self.allocations, _DEPLOYMENT,
                self.guests, _NOW,
            )

    def test_rejects_wrong_guest_identity_or_disk_pair(self):
        first, *rest = self.guests
        with self.assertRaisesRegex(ValueError, "duplicate QEMU guest ip"):
            self.record((replace(first, ip=rest[0].ip), *rest))
        for invalid in (
            replace(first, vm_id=True),
            replace(first, uuid=rest[0].uuid),
            replace(first, ip="192.168.010.2"),
            replace(first, owner_id="unknown"),
            replace(first, owner_login="wrong"),
            replace(
                first, overlay_path=Path("/different/.continuum/images") / first.overlay_path.name
            ),
            replace(first, cloud_init_path=first.overlay_path),
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.record((invalid, *rest))
        with self.assertRaisesRegex(ValueError, "VM IDs"):
            self.record(self.guests[:-1])

    def test_incompatible_or_legacy_state_rejects_without_replacing_it(self):
        path = self.write(self.record())
        before = path.read_bytes()
        self.source["run"]["targets"] = ["software", "benchmark"]
        self.source["infrastructure"]["clusters"][0]["resources"]["vms"]["spec"]["cores"] = 3
        changed = self.resolve()
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            self.load(changed)
        self.assertEqual(path.read_bytes(), before)
        path.write_text('{"kind":"ContinuumState","schema_version":2}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "schema_version"):
            self.load(changed)

    def test_registry_port_change_cannot_resume_or_replace_existing_state(self):
        """Keep the saved deployment intact when a different registry is configured."""
        path = self.write(self.record())
        before = path.read_bytes()
        self.source['run']['targets'] = ['software', 'benchmark']
        self.environment['provider']['config']['registry_port'] = 51193
        with self.assertRaisesRegex(ValueError, 'fingerprint'):
            self.load(self.resolve())
        self.assertEqual(path.read_bytes(), before)

    def test_rejects_swapped_vm_ids_with_valid_guest_bindings(self):
        first, second, *rest = self.guests
        swapped = (replace(first, vm_id=second.vm_id), replace(second, vm_id=first.vm_id), *rest)
        with self.assertRaisesRegex(ValueError, "allocation"):
            self.record(swapped)
        path = self.write(self.record())
        saved = json.loads(path.read_bytes())
        saved["guests"][0]["vm_id"], saved["guests"][1]["vm_id"] = (
            second.vm_id, first.vm_id,
        )
        path.write_text(json.dumps(saved), encoding="utf-8")
        self.source["run"]["targets"] = ["software", "benchmark"]
        with self.assertRaisesRegex(ValueError, "allocation"):
            self.load(self.resolve())

    def test_stale_publication_cannot_regress_completed_software(self):
        initial = self.record()
        self.write(initial)
        software = self.advance(initial, "software")
        path = self.write(software)
        saved = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "next"):
            self.write(initial)
        self.assertEqual(path.read_bytes(), saved)

    def test_same_deployment_cannot_change_observed_guest_identity(self):
        initial = self.record()
        path = self.write(initial)
        before = path.read_bytes()
        phase = self.advance(initial, "software")
        changed = replace(phase.guests[0], uuid=str(UUID(int=999)))
        with self.assertRaisesRegex(ValueError, "cannot change guest bindings"):
            self.write(replace(phase, guests=(changed, *phase.guests[1:])))
        self.assertEqual(path.read_bytes(), before)

    def test_fresh_deployment_may_replace_valid_prior_state_only_after_infrastructure(self):
        original = self.record()
        path = self.write(original)
        new_id = str(UUID(int=200))
        unsupported = replace(self.advance(original, "software"), deployment_id=new_id)
        with self.assertRaisesRegex(ValueError, "publish infrastructure first"):
            self.write(unsupported)
        fresh = replace(original, deployment_id=new_id)
        self.write(fresh)
        self.assertEqual(json.loads(path.read_bytes())["deployment_id"], new_id)
        path.write_text('{"kind":"ContinuumState","schema_version":2}', encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "invalid previous state"):
            self.write(original)
        self.assertEqual(path.read_bytes(), before)

    def test_failed_replace_preserves_previous_receipt(self):
        original = self.record()
        path = self.write(original)
        old_bytes = path.read_bytes()
        later = self.advance(original, "software")
        with patch(
            "input.configuration.runtime_receipt.os.replace", side_effect=OSError("replace")
        ):
            with self.assertRaisesRegex(OSError, "replace"):
                self.write(later)
        self.assertEqual(path.read_bytes(), old_bytes)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_post_replace_failure_distinguishes_published_receipt(self):
        with patch(
            "input.configuration.runtime_receipt.os.fsync", side_effect=(None, OSError("sync"))
        ):
            with self.assertRaisesRegex(ReceiptDurabilityError, "replaced.*directory"):
                self.write(self.record())
        self.assertTrue(state_file_path(self.experiment).exists())

    def test_invalid_duplicate_json_state_rejects(self):
        path = self.write(self.record())
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace('"schema_version":3', '"schema_version":2,"schema_version":3'))
        self.source["run"]["targets"] = ["software", "benchmark"]
        resume = self.resolve()
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            self.load(resume)

    def test_rejects_naive_or_backdated_completion(self):
        with self.assertRaisesRegex(ValueError, "timezone"):
            record_infrastructure(
                self.experiment, self.prepared, self.owners, self.allocations, _DEPLOYMENT,
                self.guests, _NOW.replace(tzinfo=None),
            )
        with self.assertRaisesRegex(ValueError, "predates"):
            self.advance(self.record(), "software", _NOW - timedelta(seconds=1))
