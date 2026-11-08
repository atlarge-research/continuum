"""Synthetic explicit-provenance fixtures, never live Columbo evidence."""
import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("columbo_analysis", ROOT / "projects/columbo/analysis.py")
analysis = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analysis)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def fixture(root):
    current = {"namespace": "default", "job": "empty-1", "job_uid": "job-uid",
               "pod": "empty-1-abc", "pod_uid": "pod-uid", "owner_job_uid": "job-uid",
               "container_id": "containerd://fixture", "attempt_id": "one-attempt"}
    specs = [("0028", "controller-manager", "job=default/empty-1"),
             ("0277", "controller-manager", "job=default/empty-1"),
             ("0124", "scheduler", "Add pod to scheduling queue pod=default/empty-1-abc"),
             ("0500", "kubelet", "Kubelet starts processing pod pod=default/empty-1-abc"),
             ("0514", "kubelet", "Start containers pod=default/empty-1-abc"),
             ("application", "application", "")]
    proof = {"schema_version": 1, "current": current, "origin": {"timestamp_ns": 1000000000,
             "clock_id": "clock"}, "clocks": {"clock": {"node_uid": "node", "boot_id": "boot",
             "offset_ns": 0, "uncertainty_ns": 0, "window_start_ns": 0,
             "window_end_ns": 10000000000, "proof_sha256": "c" * 64}},
             "creation": {"job_uid": "job-uid", "pod_uid": "pod-uid", "attempt_id": "one-attempt",
                          "successful": True, "proof_sha256": "d" * 64}, "associations": []}
    manifest = {"schema_version": 1, "case": "r03-call-1", "run_id": "synthetic-only",
                "source_commit": "1" * 40, "files": []}
    proof["source_commit"] = manifest["source_commit"]
    proof["source_artifacts"] = {component: "a" * 64 for _code, component, _tail in specs}
    for i, (code, component, tail) in enumerate(specs):
        raw = (("1970-01-01T00:00:07.000000001Z stdout F Start the application" if i == 5 else
                "I fixture.go:1] %!s(int64=" + str((i + 2) * 1000000000) +
                ") [CONTINUUM] " + code + " " + tail) + "\n").encode()
        name = "raw" + str(i) + ".log"
        (root / name).write_bytes(raw)
        manifest["files"].append({"path": name, "bytes": len(raw), "sha256": digest(raw),
            "component": component, "node_uid": "node", "boot_id": "boot", "clock_id": "clock",
            "source_sha256": "a" * 64})
        proof["associations"].append({"file": name, "line": 1, "raw_sha256": digest(raw[:-1]),
            "event": code, **current, "node_uid": "node", "boot_id": "boot", "source_sha256": "a" * 64})
    save_proof(root, manifest, proof)
    return manifest, proof


def save_proof(root, manifest, proof):
    raw = (json.dumps(proof, sort_keys=True) + "\n").encode()
    (root / "proof.json").write_bytes(raw)
    manifest["proof"] = {"path": "proof.json", "bytes": len(raw), "sha256": digest(raw)}


class ColumboAnalysisTests(unittest.TestCase):
    def test_timestamp_tokens_never_salvage_a_numeric_suffix(self):
        for token in ("-1", "abc123", "1.5", "%!s(int64=-1)", "%!d(int64=123)",
                      "99999999999999999999", "+123"):
            with self.subTest(token=token), self.assertRaises(ValueError):
                analysis.parse_event(token + " [CONTINUUM] 0028 job=x/y")
        for prefix in ("noise file.go:1] ", "I arbitrary prefix file.go:1] ",
                       "2000000000 ", "I1108 99:00:00.000001 123 file.go:1] ", "\n"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                analysis.parse_event(prefix + "123 [CONTINUUM] 0028 job=x/y")
        for prefix in ("", "I fixture.go:1] ",
                       "I1108 12:34:56.123456    123 job_controller.go:1377] ",
                       "W1108 00:00:00.000001 1 kubelet.go:1672] "):
            for token in ("2000000000", "%!s(int64=2000000000)"):
                with self.subTest(prefix=prefix, token=token):
                    event = analysis.parse_event(prefix + token + " [CONTINUUM] 0028 job=x/y")
                    self.assertEqual(event["timestamp_ns"], 2000000000)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof = fixture(root)
            for index in range(5):
                row = manifest["files"][index]
                path = root / row["path"]
                raw = path.read_bytes().replace(b"I fixture.go:1] ",
                    b"I1108 12:34:56.123456    123 fixture.go:1] ")
                path.write_bytes(raw)
                row.update(bytes=len(raw), sha256=digest(raw))
                proof["associations"][index]["raw_sha256"] = digest(raw[:-1])
            save_proof(root, manifest, proof)
            result = analysis.analyze(manifest, root)
            self.assertTrue(result["analysis_complete"], result["holds"])
            self.assertFalse(result["qualified"])

    def test_malformed_timestamp_full_chain_retains_raw_without_complete_analysis(self):
        for token in ("-2000000000", "abc2000000000", "1.2000000000"):
            with self.subTest(token=token), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof = fixture(root)
                row = manifest["files"][0]
                raw = ("I fixture.go:1] " + token +
                       " [CONTINUUM] 0028 job=default/empty-1\n").encode()
                (root / row["path"]).write_bytes(raw)
                row.update(bytes=len(raw), sha256=digest(raw))
                proof["associations"][0]["raw_sha256"] = digest(raw[:-1])
                save_proof(root, manifest, proof)
                result = analysis.analyze(manifest, root)
                self.assertFalse(result["analysis_complete"])
                self.assertEqual(result["events"][0]["raw"], raw[:-1].decode())
                self.assertIn("parse_error", result["events"][0])
                self.assertIsNone(result["timings"][0]["offset_ns"])
                self.assertFalse(result["qualified"])

    def test_exact_three_pod_payloads_reject_spoofing_in_complete_chain(self):
        for index in (2, 3, 4):
            for change in ("notpod", "prefix", "duplicate", "conflict", "suffix"):
                with self.subTest(index=index, change=change), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    manifest, proof = fixture(root)
                    row = manifest["files"][index]
                    path = root / row["path"]
                    raw = path.read_bytes()
                    if change == "notpod":
                        raw = raw.replace(b"pod=", b"notpod=")
                    elif change == "prefix":
                        code = ("0124" if index == 2 else "0500" if index == 3 else "0514").encode()
                        raw = raw.replace(code + b" ", code + b" spoof ", 1)
                    elif change == "duplicate":
                        raw = raw.replace(b"pod=", b"pod=default/empty-1-abc pod=")
                    elif change == "conflict":
                        raw = raw.replace(b"pod=", b"pod=default/foreign pod=")
                    else:
                        raw = raw[:-1] + b" appended=yes\n"
                    path.write_bytes(raw)
                    row.update(bytes=len(raw), sha256=digest(raw))
                    proof["associations"][index]["raw_sha256"] = digest(raw[:-1])
                    save_proof(root, manifest, proof)
                    result = analysis.analyze(manifest, root)
                    self.assertFalse(result["analysis_complete"])
                    self.assertFalse(result["qualified"])
                    self.assertEqual(result["events"][index]["raw"], raw[:-1].decode())
                    self.assertIsNone(result["timings"][index]["offset_ns"])

    def test_catalog_preserves_the_exact_six_case_meanings(self):
        catalog = json.loads((ROOT / "projects/columbo/cases.json").read_bytes())
        self.assertEqual(catalog["case"], "r03-call-1")
        self.assertFalse(catalog["runtime_ready"])
        self.assertEqual([(x["marker"], x["column"]) for x in catalog["timings"]],
                         [(code, field) for code, field, _component in analysis.FIELDS])
        self.assertEqual(catalog["shape"]["cloud_nodes"], 2)
        self.assertEqual(catalog["shape"]["empty_workers"], 1)

    def test_explicit_synthetic_chain_and_nanosecond_offsets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _ = fixture(root)
            result = analysis.analyze(manifest, root)
        self.assertTrue(result["analysis_complete"])
        self.assertFalse(result["qualified"])
        self.assertEqual([x["offset_ns"] for x in result["timings"]],
                         [1000000000, 2000000000, 3000000000, 4000000000, 5000000000, 6000000001])
        self.assertEqual(result["events"][0]["line"], 1)
        self.assertIn("%!s(int64=", result["events"][0]["raw"])

    def test_recovered_names_without_per_event_binding_hold(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof = fixture(root)
            proof["associations"] = []
            save_proof(root, manifest, proof)
            result = analysis.analyze(manifest, root)
        self.assertFalse(result["analysis_complete"])
        self.assertEqual(len(result["events"]), 6)
        self.assertTrue(all(x["offset_ns"] is None for x in result["timings"]))

    def test_current_identity_owner_attempt_and_source_mismatch_hold(self):
        for field, value in (("pod_uid", "other"), ("job_uid", "other"),
                             ("owner_job_uid", "other"), ("container_id", "other"),
                             ("attempt_id", "other"), ("node_uid", "other"),
                             ("boot_id", "other"), ("source_sha256", "b" * 64)):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof = fixture(root)
                proof["associations"][0][field] = value
                save_proof(root, manifest, proof)
                self.assertFalse(analysis.analyze(manifest, root)["analysis_complete"])

    def test_duplicate_missing_and_failed_creation_hold(self):
        for change in ("duplicate", "missing", "failed"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof = fixture(root)
                if change == "failed":
                    proof["creation"]["successful"] = False
                elif change == "duplicate":
                    proof["associations"].append(copy.deepcopy(proof["associations"][0]))
                else:
                    manifest["files"].pop()
                save_proof(root, manifest, proof)
                self.assertFalse(analysis.analyze(manifest, root)["analysis_complete"])

    def test_clock_missing_window_uncertainty_and_negative_hold(self):
        for change in ("missing", "window", "uncertainty", "negative", "boolean"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof = fixture(root)
                clock = proof["clocks"]["clock"]
                if change == "missing":
                    proof["clocks"] = {}
                elif change == "window":
                    clock["window_end_ns"] = 1000000001
                elif change == "uncertainty":
                    clock["uncertainty_ns"] = 2000000000
                elif change == "negative":
                    proof["origin"]["timestamp_ns"] = 9000000000
                else:
                    clock["offset_ns"] = True
                save_proof(root, manifest, proof)
                self.assertFalse(analysis.analyze(manifest, root)["analysis_complete"])

    def test_inputs_are_exact_no_discovery_symlink_or_traversal(self):
        for change in ("hash", "symlink", "traversal", "missing"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, _ = fixture(root)
                row = manifest["files"][0]
                if change == "hash":
                    row["sha256"] = "0" * 64
                elif change == "traversal":
                    row["path"] = "../other"
                elif change == "missing":
                    (root / row["path"]).unlink()
                else:
                    source = root / row["path"]
                    source.rename(root / "original")
                    source.symlink_to(root / "original")
                self.assertFalse(analysis.analyze(manifest, root)["analysis_complete"])

    def test_strict_timestamp_and_auxiliary_marker_preservation(self):
        for raw in (b"99999999999999999999 [CONTINUUM] 0028 job=default/empty-1\n",
                    b"NaN [CONTINUUM] 0028 job=default/empty-1\n",
                    b"2000000000 [CONTINUUM] 0200\n"):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, _ = fixture(root)
                row = manifest["files"][0]
                (root / row["path"]).write_bytes(raw)
                row.update(bytes=len(raw), sha256=digest(raw))
                result = analysis.analyze(manifest, root)
                self.assertFalse(result["analysis_complete"])
                self.assertEqual(result["events"][0]["raw"], raw[:-1].decode())

    def test_determinism_and_finite_limits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _ = fixture(root)
            self.assertEqual(analysis.analyze(manifest, root), analysis.analyze(manifest, root))
            for field, value in (("bytes", 33554433), ("path", "/absolute")):
                changed = copy.deepcopy(manifest)
                changed["files"][0][field] = value
                self.assertFalse(analysis.analyze(changed, root)["analysis_complete"])

    def test_timezone_equivalence_without_hour_repair(self):
        self.assertEqual(analysis.timestamp("1970-01-01T02:00:07.000000001+02:00"), 7000000001)
        self.assertEqual(analysis.timestamp("1970-01-01T00:00:07.000000001Z"), 7000000001)
        for value in ("1970-01-01T00:00:07", "1970-01-01T00:00:07.1234567890Z",
                      "1970-01-01T00:00:07+24:00", "1970-01-01T00:00:60Z"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                analysis.timestamp(value)

    def test_raw_duplicate_wrong_component_and_creation_binding(self):
        for change in ("raw-duplicate", "component", "creation-UID", "creation-attempt"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof = fixture(root)
                if change == "raw-duplicate":
                    row = manifest["files"][0]
                    raw = (root / row["path"]).read_bytes() * 2
                    (root / row["path"]).write_bytes(raw)
                    row.update(bytes=len(raw), sha256=digest(raw))
                elif change == "component":
                    manifest["files"][0]["component"] = "scheduler"
                elif change == "creation-UID":
                    proof["creation"]["pod_uid"] = "other"
                else:
                    proof["creation"]["attempt_id"] = "other"
                save_proof(root, manifest, proof)
                self.assertFalse(analysis.analyze(manifest, root)["analysis_complete"])

    def test_missing_proof_preserves_raw_and_output_exhaustion_disclosed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _ = fixture(root)
            (root / "proof.json").unlink()
            result = analysis.analyze(manifest, root)
            self.assertFalse(result["analysis_complete"])
            self.assertEqual(len(result["events"]), 6)
            self.assertEqual(len(result["declared_inputs"]), 7)
            manifest, _ = fixture(root)
            with patch.object(analysis, "OUTPUT_CAP", 1000):
                result = analysis.analyze(manifest, root)
            self.assertTrue(result["events_omitted"])
            self.assertFalse(result["analysis_complete"])
            self.assertTrue((root / "raw0.log").is_file())

    def test_finite_line_count_and_line_bytes_do_not_claim_complete(self):
        for raw in (b"x" * 65537 + b"\n", b"x\n" * 100001):
            with self.subTest(size=len(raw)), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, _ = fixture(root)
                row = manifest["files"][0]
                (root / row["path"]).write_bytes(raw)
                row.update(bytes=len(raw), sha256=digest(raw))
                result = analysis.analyze(manifest, root)
                self.assertFalse(result["analysis_complete"])
                self.assertTrue(any("cap" in hold for hold in result["holds"]))

    def test_json_ambiguity_rejected_and_normal_cli_only_emits_json(self):
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}'):
            with self.assertRaises(ValueError):
                analysis.decode(raw)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _ = fixture(root)
            raw = analysis.encode(manifest)
            path = root / "manifest.json"
            path.write_bytes(raw)
            command = [sys.executable, "-B", str(ROOT / "projects/columbo/analysis.py"),
                       "--manifest", str(path), "--sha256", digest(raw)]
            child = subprocess.run(command, capture_output=True, check=False, timeout=5)
            self.assertEqual(child.returncode, 0, child.stderr)
            result = json.loads(child.stdout)
            self.assertTrue(result["analysis_complete"])
            self.assertFalse(result["qualified"])
            child = subprocess.run(command[:-1] + ["0" * 64], capture_output=True,
                                   check=False, timeout=5)
            self.assertNotEqual(child.returncode, 0)
            self.assertEqual(child.stdout, b"")

    def test_explicit_cross_node_clock_mapping_and_boot_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof = fixture(root)
            proof["clocks"]["worker-clock"] = {**proof["clocks"]["clock"],
                "node_uid": "worker", "boot_id": "worker-boot", "offset_ns": -1000000000,
                "uncertainty_ns": 50}
            for index in (3, 4, 5):
                row = manifest["files"][index]
                row.update(node_uid="worker", boot_id="worker-boot", clock_id="worker-clock")
                path = root / row["path"]
                raw = path.read_bytes()
                if index == 5:
                    raw = raw.replace(b"00:00:07", b"00:00:08")
                else:
                    raw = raw.replace(str((index + 2) * 1000000000).encode(),
                                      str((index + 3) * 1000000000).encode())
                path.write_bytes(raw)
                row.update(bytes=len(raw), sha256=digest(raw))
                proof["associations"][index].update(node_uid="worker", boot_id="worker-boot",
                    raw_sha256=digest(raw[:-1]))
            save_proof(root, manifest, proof)
            result = analysis.analyze(manifest, root)
            self.assertTrue(result["analysis_complete"], result["holds"])
            self.assertEqual(result["timings"][-1]["offset_ns"], 6000000001)
            proof["clocks"]["worker-clock"]["boot_id"] = "previous-boot"
            save_proof(root, manifest, proof)
            self.assertFalse(analysis.analyze(manifest, root)["analysis_complete"])

    def test_failed_input_admission_does_not_reset_aggregate_reservation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _ = fixture(root)
            for row in manifest["files"][:2]:
                row["bytes"] = 17 * 1024 * 1024
            result = analysis.analyze(manifest, root)
            self.assertFalse(result["analysis_complete"])
            self.assertTrue(any("aggregate input byte cap" in hold for hold in result["holds"]))
            self.assertGreater(result["input_bytes_reserved"], 17 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
