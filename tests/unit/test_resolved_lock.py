"""Tests for canonical resolved lock writing, replay and resume compatibility."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import (
    LockDurabilityError,
    load_lock,
    prepare_lock,
    replay_lock,
    write_lock,
)
from resource_manager.owned_plan import plan_snapshot
from tests.unit.workload_fixtures import pilot_pin_fixture


ROOT = Path(__file__).resolve().parents[2]
CASE = ROOT / "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"


class LockSourceCase(unittest.TestCase):
    """Provide fresh experiment, environment and software inputs to lock readers."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "experiment.yaml"
        self.env_path = self.root / "environment.yaml"
        self.software_path = self.root / "software.yaml"
        self.lock_path = self.root / "private" / "experiment.lock.json"
        self.source = yaml.safe_load(CASE.read_bytes())
        self.source["use"] = {"environment": "environment.yaml", "software": "software.yaml"}
        profiles = ROOT / "configs/profiles"
        self.environment = yaml.safe_load(
            (profiles / "environment/local-qemu-netperf-ip101.yaml").read_bytes()
        )
        self.environment["provider"]["config"]["base_path"] = str(self.root / "old/../base")
        self.software = yaml.safe_load(
            (profiles / "software/k8s-endpoint-runtime.yaml").read_bytes()
        )
        del self.software["software"]["modules"][0]["config"]["kube_version"]

    def resolve(self):
        for path, source in (
            (self.path, self.source),
            (self.env_path, self.environment),
            (self.software_path, self.software),
        ):
            path.write_text(yaml.safe_dump(source), encoding="utf-8")
        return resolve_experiment(self.path)


class ResolvedLockTests(LockSourceCase):
    """Exercise lock publication, replay and integrity checks."""

    def rewrite_with_checksum(self, document):
        payload = document["payload"]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        document["payload_sha256"] = hashlib.sha256(encoded.encode()).hexdigest()
        self.lock_path.write_text(json.dumps(document), encoding="utf-8")

    def test_document_replay_recomputes_plan_without_rereading_paths(self):
        """A rehashed plan must still match the one derived from the portable settings."""
        prepared = prepare_lock(self.resolve())
        document = json.loads(prepared.serialized)
        with patch("input.configuration.resolved_lock.read_json_object",
                   side_effect=AssertionError("unexpected path read")):
            experiment, plan = replay_lock(document)
        self.assertEqual(prepared.serialized, prepare_lock(experiment).serialized)
        self.assertEqual(plan_snapshot(plan), plan_snapshot(prepared.plan))
        with self.assertRaisesRegex(ValueError, "portable.*mapping"):
            replay_lock([], label="portable")
        document["payload"]["plan"]["targets"] = []
        self.lock_path.parent.mkdir()
        self.rewrite_with_checksum(document)
        with self.assertRaisesRegex(ValueError, "portable.*recomputed"):
            replay_lock(document, label="portable")

    def test_offline_lock_replay_allows_equivalent_json_formatting(self):
        """Exact wire bytes are required for live continuation only."""
        prepared = write_lock(self.lock_path, self.resolve())
        self.lock_path.write_bytes(prepared.serialized + b" ")
        experiment, plan = load_lock(self.lock_path)
        self.assertEqual(prepare_lock(experiment).serialized, prepared.serialized)
        self.assertEqual(plan_snapshot(plan), plan_snapshot(prepared.plan))

    def test_explicit_qemu_placement_survives_lock_replay_and_binds_resume_identity(self):
        """Changing an admitted owner cannot silently resume a different deployment."""
        config = self.environment['provider']['config']
        config['external_physical_machines'] = ['matthijs@node3']
        ids = [str(vm.vm_id) for vm in self.resolve().infrastructure.resources]
        config['placement'] = dict.fromkeys(ids, 'local')
        first = write_lock(self.lock_path, self.resolve())
        replay, _ = load_lock(self.lock_path)
        self.assertEqual(dict(replay.provider.config['placement']), config['placement'])
        config['placement'][ids[-1]] = 'matthijs@node3'
        second = prepare_lock(self.resolve())
        self.assertNotEqual(first.resume_fingerprint, second.resume_fingerprint)

    def test_rejects_deferred_providers_and_unknown_qemu_options(self):
        """The resolver must not accept historical providers or stray QEMU settings."""
        provider = self.environment["provider"]
        for name in ("aws", "gcp", "baremetal"):
            with self.subTest(name=name), patch.dict(provider, name=name):
                with self.assertRaisesRegex(ValueError, f"unknown infrastructure module {name!r}"):
                    self.resolve()
        provider["config"]["registry_refresh"] = "all"
        with self.assertRaisesRegex(ValueError, r"provider\.config\.registry_refresh: unexpected"):
            self.resolve()

    def test_qemu_registry_port_roundtrips_without_injecting_an_absent_default(self):
        """Keep old lock bytes stable and bind explicit registry ports to resume identity."""
        original = write_lock(self.lock_path, self.resolve())
        replay, _ = load_lock(self.lock_path)
        self.assertNotIn('registry_port', replay.provider.config)
        self.assertEqual(prepare_lock(replay).serialized, original.serialized)
        self.environment['provider']['config']['registry_port'] = 51193
        selected = write_lock(self.lock_path, self.resolve())
        replay, _ = load_lock(self.lock_path)
        self.assertEqual(replay.provider.config['registry_port'], 51193)
        self.assertEqual(prepare_lock(replay).serialized, selected.serialized)
        self.assertNotEqual(original.resume_fingerprint, selected.resume_fingerprint)

    def test_qemu_registry_port_requires_an_exact_unprivileged_port_integer(self):
        """Reject boolean, coerced and out-of-range registry port inputs."""
        config = self.environment['provider']['config']
        for port in (True, False, '51193', 51193.0, None, 1023, 65536):
            with self.subTest(port=port):
                config['registry_port'] = port
                with self.assertRaisesRegex(ValueError, 'registry_port.*integer'):
                    self.resolve()
        for port in (1024, 65535):
            with self.subTest(port=port):
                config['registry_port'] = port
                self.assertEqual(self.resolve().provider.config['registry_port'], port)

    def test_qemu_registry_namespace_is_explicit_and_binds_retained_state(self):
        config = self.environment['provider']['config']
        original = prepare_lock(self.resolve())
        self.assertNotIn('registry_namespace', self.resolve().provider.config)
        config['registry_namespace'] = 'continuum/course'
        selected = write_lock(self.lock_path, self.resolve())
        replay, _ = load_lock(self.lock_path)
        self.assertEqual(replay.provider.config['registry_namespace'], 'continuum/course')
        self.assertEqual(prepare_lock(replay).serialized, selected.serialized)
        self.assertNotEqual(original.resume_fingerprint, selected.resume_fingerprint)

        for invalid in ('course', 'continuum', 'continuum/../stock',
                        'continuum/Upper', 'continuum/a:tag', True):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'registry_namespace'):
                config['registry_namespace'] = invalid
                self.resolve()

    def test_explicit_qemu_placement_rejects_invalid_config_or_incomplete_plan(self):
        """Descriptor validation and planning reject malformed or partial ownership."""
        config = self.environment['provider']['config']
        for mapping in ({'01': 'local'}, {'0': 'local'}, {1: 'local'}, {'1': 'unknown'},
                        {'1': True}, [], {}):
            config['placement'] = mapping
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                prepare_lock(self.resolve())
        config['placement'] = {'1': 'local'}
        with self.assertRaisesRegex(ValueError, 'placement.*every VM'):
            prepare_lock(self.resolve())

    def test_replay_preserves_defaults_scope_plan_and_source_receipts_offline(self):
        self.environment["provider"]["config"]["base_path"] = "~/old/../base"
        self.source["infrastructure"]["clusters"][1]["resources"]["vms"]["spec"]["memory_gb"] = 0.5
        with patch.dict("os.environ", HOME=str(self.root)):
            original = self.resolve()
        expected_sources = [
            (str(path.resolve()), hashlib.sha256(path.read_bytes()).hexdigest())
            for path in (self.path, self.env_path, self.software_path)
        ]
        self.path.write_text("tampered", encoding="utf-8")
        self.env_path.unlink()
        self.software_path.unlink()
        self.lock_path.parent.mkdir()
        self.lock_path.write_text("stale", encoding="utf-8")
        self.lock_path.chmod(0o644)
        written = write_lock(self.lock_path, original)
        document = json.loads(self.lock_path.read_bytes())
        self.assertEqual(stat.S_IMODE(self.lock_path.stat().st_mode), 0o600)
        self.assertEqual(document["schema_version"], 2)
        self.assertEqual(
            [(entry["path"], entry["sha256"]) for entry in document["payload"]["sources"]],
            expected_sources,
        )
        self.assertEqual(original.provider.config["base_path"], str(self.root / "base"))
        self.assertEqual(original.software[0].config["kube_version"], "v1.27.0")
        resolved, plan = load_lock(self.lock_path)
        self.assertEqual(resolved, original)
        self.assertEqual(
            [vm.spec.memory_gb for vm in resolved.infrastructure.resources], [4, 4, 0.5, 0.5],
        )
        self.assertEqual(prepare_lock(resolved).serialized, written.serialized)
        self.assertEqual(plan_snapshot(plan), plan_snapshot(written.plan))
        self.assertEqual(resolved.sources, original.sources)

    def test_rejects_legacy_lock_and_detects_checksum_mismatch(self):
        write_lock(self.lock_path, self.resolve())
        document = json.loads(self.lock_path.read_bytes())
        document["payload"]["settings"]["run"]["registry_refresh"] = "all"
        self.lock_path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "payload checksum"):
            load_lock(self.lock_path)
        self.lock_path.write_text('{"kind":"ContinuumExperimentLock","schema_version":1}')
        with self.assertRaisesRegex(ValueError, "schema_version"):
            load_lock(self.lock_path)

    def _configure_pins(self):
        kube, vision = pilot_pin_fixture()
        self.software["software"]["modules"][0]["config"]["image_pins"] = kube
        self.source["benchmark"]["config"]["image_pins"] = vision
        self.source["benchmark"]["assign_to"]["match"]["role"] = "worker"
        return kube, vision

    def test_pinned_lock_replays_and_software_pins_control_resume_compatibility(self):
        """Only installed software image intent contributes to the resume fingerprint."""
        kube, vision = self._configure_pins()
        original = write_lock(self.lock_path, self.resolve())
        _, replayed = load_lock(self.lock_path)
        self.assertEqual(replayed.image_declarations, original.plan.image_declarations)
        document = json.loads(self.lock_path.read_bytes())
        document["payload"]["plan"]["phases"][2]["images"][0]["target_vm_ids"] = [1]
        self.rewrite_with_checksum(document)
        with self.assertRaisesRegex(ValueError, "recomputed"):
            load_lock(self.lock_path)

        vision["publisher"]["config_digest"] = "sha256:" + "f" * 64
        benchmark_changed = prepare_lock(self.resolve())
        self.assertNotEqual(benchmark_changed.serialized, original.serialized)
        self.assertEqual(benchmark_changed.resume_fingerprint, original.resume_fingerprint)

        kube["etcd"]["config_digest"] = "sha256:" + "e" * 64
        self.assertNotEqual(prepare_lock(self.resolve()).resume_fingerprint,
                            original.resume_fingerprint)

    def test_incomplete_unpinned_or_unofficial_module_pins_fail_resolution(self):
        """Reject partial roles, mutable sources and instrumented Kubernetes repositories."""
        kube, vision = self._configure_pins()
        subscriber = vision.pop("subscriber")
        with self.assertRaisesRegex(ValueError, "image_pins"):
            self.resolve()
        vision["subscriber"] = subscriber
        original = subscriber["source_ref"]
        subscriber["source_ref"] = "docker.io/example/image-classification:tag"
        with self.assertRaisesRegex(ValueError, "image_pins"):
            self.resolve()
        subscriber["source_ref"] = original
        subscriber["source_ref"] = original.replace("docker.io", "fake.localhost")
        with self.assertRaisesRegex(ValueError, "image_pins.*loopback"):
            self.resolve()
        subscriber["source_ref"] = original
        config_digest = subscriber.pop("config_digest")
        with self.assertRaisesRegex(ValueError, "image_pins.*config_digest"):
            self.resolve()
        subscriber["config_digest"] = config_digest
        kube["etcd"]["source_ref"] = kube["etcd"]["source_ref"].replace(
            "registry.k8s.io/etcd", "docker.io/example/etcd",
        )
        with self.assertRaisesRegex(ValueError, "registry.k8s.io/etcd"):
            self.resolve()

    def test_roundtrip_preserves_exponents_and_non_bmp_unicode(self):
        overrides = self.source["infrastructure"]["network"]["overrides"]
        overrides["cloud_latency_avg"] = 1e-7
        overrides["cloud_throughput"] = 1e25
        self.source["benchmark"]["tags"]["benchmark.role"] = "sample 🛰"
        original = self.resolve()
        write_lock(self.lock_path, original)
        replay, _ = load_lock(self.lock_path)
        self.assertEqual(replay, original)
        self.assertEqual(replay.infrastructure.network.overrides["cloud_latency_avg"], 1e-7)
        self.assertEqual(replay.infrastructure.network.overrides["cloud_throughput"], 1e25)
        self.assertEqual(replay.benchmark.tags["benchmark.role"], "sample 🛰")

    def test_rejects_duplicate_keys_and_nonfinite_json_numbers(self):
        write_lock(self.lock_path, self.resolve())
        source = self.lock_path.read_text(encoding="utf-8")
        for raw, diagnostic in (
            (source.replace('"schema_version":2', '"schema_version":1,"schema_version":2'),
             "duplicate JSON key"),
            (source.replace('"schema_version":2', '"schema_version":NaN'), "non-finite"),
            (source.replace('"schema_version":2', '"schema_version":1e999'), "non-finite"),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.lock_path.write_text(raw, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, diagnostic):
                    load_lock(self.lock_path)

    def test_replay_rejects_numbers_too_large_for_float(self):
        """Recomputed checksums cannot bypass numeric validation."""
        document = json.loads(write_lock(self.lock_path, self.resolve()).serialized)
        infrastructure = document["payload"]["settings"]["infrastructure"]
        for fields, key in (
            (infrastructure["clusters"][0]["resources"]["vms"]["spec"], "memory_gb"),
            (infrastructure["network"]["overrides"], "cloud_latency_avg"),
        ):
            with self.subTest(key=key), patch.dict(fields, {key: 10**400}):
                self.rewrite_with_checksum(document)
                with self.assertRaisesRegex(ValueError, f"{key}: must be finite"):
                    load_lock(self.lock_path)

    def test_rejects_rechecksummed_tampering_and_boolean_integer_equivalence(self):
        written = write_lock(self.lock_path, self.resolve())
        for field in ("action", "scope", "assignment"):
            with self.subTest(field=field):
                document = json.loads(written.serialized)
                payload = document["payload"]
                module = payload["settings"]["software"]["modules"][0]
                if field == "action":
                    payload["plan"]["phases"][1]["actions"][0]["vm_ids"][0] = True
                elif field == "scope":
                    module["scope_identities"][0]["vm_id"] = 9
                else:
                    module["resolved_vm_ids"][0] = 9
                self.rewrite_with_checksum(document)
                with self.assertRaisesRegex(ValueError, "recomputed"):
                    load_lock(self.lock_path)

    def test_rejects_invalid_source_receipts_even_with_recomputed_checksum(self):
        written = write_lock(self.lock_path, self.resolve())
        for key, value in (("sha256", "A" * 64), ("path", "relative.yaml"), ("role", "software")):
            with self.subTest(key=key):
                document = json.loads(written.serialized)
                document["payload"]["sources"][0][key] = value
                self.rewrite_with_checksum(document)
                with self.assertRaisesRegex(ValueError, "sources"):
                    load_lock(self.lock_path)

    def test_replay_keeps_single_clause_software_union(self):
        self.software["software"]["modules"][0]["assign_to"] = {
            "any_of": [{"cluster": "cloud-1"}]
        }
        original = self.resolve()
        written = write_lock(self.lock_path, original)
        resolved, _ = load_lock(self.lock_path)
        self.assertEqual(prepare_lock(resolved).serialized, written.serialized)
        self.assertEqual(
            next(module.selector.id for module in resolved.software if module.id == "k8s-main"),
            original.software[0].selector.id,
        )

    def test_semantic_validation_uses_original_profile_path_without_reading_it(self):
        written = write_lock(self.lock_path, self.resolve())
        self.software_path.unlink()
        document = json.loads(written.serialized)
        module = document["payload"]["settings"]["software"]["modules"][0]
        module["config"]["invalid_option"] = True
        self.rewrite_with_checksum(document)
        with self.assertRaisesRegex(ValueError, "software.yaml.*invalid_option"):
            load_lock(self.lock_path)

    def test_resume_fingerprint_separates_phase_intent_from_installed_contract(self):
        fresh = prepare_lock(self.resolve()).resume_fingerprint
        self.software["software"]["modules"].reverse()
        self.assertEqual(prepare_lock(self.resolve()).resume_fingerprint, fresh)
        self.software["software"]["modules"].reverse()
        self.source["run"] = {"targets": ["infrastructure"], "prepare_for_resume": True}
        del self.source["benchmark"]
        self.assertEqual(prepare_lock(self.resolve()).resume_fingerprint, fresh)
        self.source["run"] = {"targets": ["software"], "registry_refresh": "all"}
        self.environment["provider"]["config"]["delete_on_exit"] = True
        self.assertEqual(prepare_lock(self.resolve()).resume_fingerprint, fresh)
        self.software["software"]["modules"][0]["config"]["cache_worker"] = True
        self.assertNotEqual(prepare_lock(self.resolve()).resume_fingerprint, fresh)
        self.software["software"]["modules"][0]["config"]["cache_worker"] = False
        self.environment["provider"]["config"]["base_path"] = str(self.root / "other")
        self.assertNotEqual(prepare_lock(self.resolve()).resume_fingerprint, fresh)
        self.environment["provider"]["config"]["base_path"] = str(self.root / "base")
        vms = self.source["infrastructure"]["clusters"][0]["resources"]["vms"]
        with patch.dict(vms, count=3):
            self.assertNotEqual(prepare_lock(self.resolve()).resume_fingerprint, fresh)
        vms["spec"]["cores"] = 3
        self.assertNotEqual(prepare_lock(self.resolve()).resume_fingerprint, fresh)

    def test_pre_replace_failure_preserves_old_lock_and_cleans_temp(self):
        experiment = self.resolve()
        before = write_lock(self.lock_path, experiment)
        updated = replace(experiment, run=replace(experiment.run, registry_refresh="all"))
        with patch("input.configuration.resolved_lock.os.replace", side_effect=OSError("replace")):
            with self.assertRaisesRegex(OSError, "replace"):
                write_lock(self.lock_path, updated)
        self.assertEqual(self.lock_path.read_bytes(), before.serialized)
        self.assertEqual(list(self.lock_path.parent.iterdir()), [self.lock_path])

    def test_post_replace_directory_sync_error_identifies_published_lock(self):
        experiment = self.resolve()
        prepare = replace(experiment, run=replace(experiment.run, registry_refresh="all"))
        write_lock(self.lock_path, experiment)
        with patch(
            "input.configuration.resolved_lock.os.fsync", side_effect=(None, OSError("sync"))
        ):
            with self.assertRaisesRegex(LockDurabilityError, "replaced.*directory"):
                write_lock(self.lock_path, prepare)
        self.assertEqual(self.lock_path.read_bytes(), prepare_lock(prepare).serialized)
