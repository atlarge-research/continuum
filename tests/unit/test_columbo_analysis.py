"""Synthetic explicit-provenance fixtures, never live Columbo evidence."""
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modules.benchmarks import analysis as evidence
from modules.benchmarks.empty import analysis

ROOT = Path(__file__).resolve().parents[2]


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


def correlated_fixture(root):
    """Synthetic versioned records matching the proposed Go scalar JSON contract."""
    manifest, proof = fixture(root)
    manifest.update(instrumentation_protocol="r03-correlated-v1", instrumentation_patch_sha256="b" * 64)
    proof["instrumentation_patch_sha256"] = manifest["instrumentation_patch_sha256"]
    proof["current"]["attempt_id"] = "11"
    proof["creation"]["attempt_id"] = "11"
    proof["current_cri"] = {"pod_uid": "pod-uid", "container_id": "containerd://fixture",
                            "container_name": "empty-1", "container_attempt": 0,
                            "sandbox_id": "sandbox", "sandbox_attempt": 0,
                            "container_inspect_sha256": "8" * 64,
                            "sandbox_inspect_sha256": "9" * 64}
    common = {"schema_version": 1, "namespace": "default", "pod_name": "empty-1-abc",
              "pod_uid": "pod-uid", "resource_version": "6", "pid": 1}
    controller = {"schema_version": 1, "component": "controller-manager", "namespace": "default",
                  "pid": 1, "job_name": "empty-1", "job_uid": "job-uid",
                  "job_resource_version": "1", "reconcile_id": 7, "create_id": 11}
    scheduler = {**common, "component": "scheduler", "owner_job_uid": "job-uid",
                 "queue_event_id": 13}
    kubelet = {**common, "component": "kubelet", "pid": 101, "sync_id": 17}
    streams = [
        ("controller.log", "controller-manager", [
            {**{k: v for k, v in controller.items() if k != "create_id"},
             "event": "0028", "wall_ns": 2000000000, "local_event_id": 7,
             "pod_uid": None, "pod_name": None},
            {**controller, "event": "0277", "wall_ns": 3000000000, "local_event_id": 11,
             "phase": "pre_create", "pod_uid": None, "pod_name": None},
            {**controller, "event": "pod_create_result", "wall_ns": 3200000000,
             "local_event_id": 11, "success": True, "stage": "created",
             "pod_uid": "pod-uid", "pod_name": "empty-1-abc", "resource_version": "5",
             "owner_job_uid": "job-uid", "owner_kind": "Job", "owner_controller": True}]),
        ("scheduler.log", "scheduler", [
            {**scheduler, "event": "0124", "wall_ns": 4000000000, "local_event_id": 13},
            {**scheduler, "event": "queue_add_result", "wall_ns": 4100000000,
             "local_event_id": 13, "success": True}]),
        ("kubelet.log", "kubelet", [
            {**kubelet, "event": "0500", "wall_ns": 5000000000, "local_event_id": 17},
            {**kubelet, "event": "0514", "wall_ns": 6000000000, "local_event_id": 17,
             "phase": "start_containers_stage", "sandbox_id": "sandbox", "sandbox_attempt": 0},
            {**kubelet, "event": "container_start_result", "wall_ns": 6200000000,
             "local_event_id": 17, "success": True, "stage": "complete",
             "container_id": "containerd://fixture", "container_name": "empty-1",
             "container_attempt": 0, "sandbox_id": "sandbox", "sandbox_attempt": 0}]),
        ("app.log", "application", ["1970-01-01T00:00:07.000000001Z stdout F Start the application"])]
    manifest["files"], proof["associations"], proof["processes"] = [], [], {}
    records = {}
    for name, component, entries in streams:
        records[name] = entries
        lines = ["[CONTINUUM-R03-CORRELATED-v1] " + json.dumps(x, sort_keys=True)
                 if isinstance(x, dict) else x for x in entries]
        raw = ("\n".join(lines) + "\n").encode()
        (root / name).write_bytes(raw)
        pid = 101 if component == "kubelet" else 1
        manifest["files"].append({"path": name, "bytes": len(raw), "sha256": digest(raw),
            "component": component, "node_uid": "node", "boot_id": "boot", "clock_id": "clock",
            "source_sha256": "a" * 64, "process_pid": pid, "process_identity_sha256": "e" * 64})
        proof["processes"][name] = {"pid": pid, "identity_sha256": "e" * 64}
        if component == "application":
            proof["processes"][name]["container_id"] = proof["current"]["container_id"]
        for line, (text, entry) in enumerate(zip(lines, entries), 1):
            proof["associations"].append({"file": name, "line": line, "raw_sha256": digest(text.encode()),
                "event": entry["event"] if isinstance(entry, dict) else "application",
                **proof["current"], "node_uid": "node", "boot_id": "boot", "source_sha256": "a" * 64})
    save_proof(root, manifest, proof)
    return manifest, proof, records


def rewrite_correlated(root, manifest, proof, records):
    for row in manifest["files"]:
        entries = records[row["path"]]
        lines = ["[CONTINUUM-R03-CORRELATED-v1] " + json.dumps(x, sort_keys=True)
                 if isinstance(x, dict) else x for x in entries]
        raw = ("\n".join(lines) + "\n").encode()
        (root / row["path"]).write_bytes(raw)
        row.update(bytes=len(raw), sha256=digest(raw))
        for association_row in proof["associations"]:
            if association_row["file"] == row["path"]:
                association_row["raw_sha256"] = digest(lines[association_row["line"] - 1].encode())
    save_proof(root, manifest, proof)


class ColumboAnalysisTests(unittest.TestCase):
    def test_causal_current_chain_keeps_83800ns_raw_delta_without_false_absolute_precision(self):
        from tests.unit.test_empty_clock import causal_fixture
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof = causal_fixture(root)
            row = next(row for row in manifest['files'] if row['component'] == 'controller-manager')
            raw = (root/row['path']).read_bytes().replace(b'3000000000', b'2000083800')
            (root/row['path']).write_bytes(raw)
            row.update(bytes=len(raw), sha256=digest(raw))
            for association in proof['associations']:
                if association['file'] == row['path']:
                    association['raw_sha256'] = digest(raw.splitlines()[association['line']-1])
            save_proof(root, manifest, proof)
            result = analysis.analyze(manifest, root)
            self.assertTrue(result['analysis_complete'], result['holds'])
            first, second = result['timings'][:2]
            self.assertEqual(second['same_clock_raw_delta_ns'], 83800)
            self.assertGreater(first['absolute_upper_ns'], second['absolute_lower_ns'])
            self.assertGreater(second['elapsed_upper_ns']-second['elapsed_lower_ns'], 83800)
            self.assertFalse(result['qualified'])

    def test_causal_cross_node_11649us_gap_requires_nonoverlapping_transport_bounds(self):
        from tests.unit.test_empty_clock import causal_fixture
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof = causal_fixture(root)
            row = next(row for row in manifest['files'] if row['component'] == 'kubelet')
            raw = (root/row['path']).read_bytes().replace(b'5000000000', b'4011649000')
            (root/row['path']).write_bytes(raw)
            row.update(bytes=len(raw), sha256=digest(raw))
            for association in proof['associations']:
                if association['file'] == row['path']:
                    association['raw_sha256'] = digest(raw.splitlines()[association['line']-1])
            save_proof(root, manifest, proof)
            result = analysis.analyze(manifest, root)
            self.assertFalse(result['analysis_complete'])
            self.assertIn('overlapping causal order 0500', ' '.join(result['holds']))
            clock = json.loads((root/'worker.json').read_bytes())
            walls = ([index*1000000000 for index in range(5)]
                     +[4000000000+index*1000000 for index in range(1, 21)]
                     +[index*1000000000 for index in range(5, 10)])
            clock['samples'] = [{'request': json.dumps({'action': 'sample', 'id': index})+'\n',
                'response': json.dumps({'type': 'sample', 'id': index, 'wall_ns': wall,
                                       'boot_id': 'worker-boot'})+'\n',
                'before_ns': wall+100, 'after_ns': wall+100000}
                for index, wall in enumerate(walls)]
            clock['final'].update(id=len(walls), samples=len(walls))
            clock['final_raw'] = json.dumps(clock['final'])+'\n'
            clock['stop_request'] = json.dumps({'action': 'stop', 'id': len(walls)})+'\n'
            raw = analysis.encode(clock)
            (root/'worker.json').write_bytes(raw)
            proof['clock_files']['worker'].update(bytes=len(raw), sha256=digest(raw))
            controller = json.loads((root/'clock.json').read_bytes())
            for sample in controller['samples']:
                sample['after_ns'] = sample['before_ns']+100000
            raw = analysis.encode(controller)
            (root/'clock.json').write_bytes(raw)
            proof['clock_files']['clock'].update(bytes=len(raw), sha256=digest(raw))
            save_proof(root, manifest, proof)
            result = analysis.analyze(manifest, root)
            self.assertTrue(result['analysis_complete'], result['holds'])
            self.assertLess(result['timings'][2]['absolute_upper_ns'],
                            result['timings'][3]['absolute_lower_ns'])

    def canonical_hunk_sections(self, raw):
        """Check this artifact's three-line context and real-change hunk contract."""
        sections = {}
        current = None
        old_count = new_count = old_expected = new_expected = 0
        active = False
        hunk = []
        for line in raw.splitlines() + ["diff --git END"]:
            if line.startswith(("diff --git ", "@@ ")) and active:
                self.assertEqual((old_count, new_count), (old_expected, new_expected))
                changes = [i for i, operand in enumerate(hunk) if operand[0] in "+-"]
                self.assertTrue(changes, "context-only hunk has no source change")
                self.assertLessEqual(changes[0], 3, "noncanonical leading context")
                self.assertLessEqual(len(hunk) - changes[-1] - 1, 3,
                                     "noncanonical trailing context")
                active = False
            if line.startswith("diff --git a/"):
                current = line.split()[2][2:]
                sections[current] = []
            elif line.startswith("@@ "):
                match = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*", line)
                self.assertIsNotNone(match)
                old_expected = int(match[2] or 1)
                new_expected = int(match[4] or 1)
                old_count = new_count = 0
                active = True
                hunk = []
            elif active:
                hunk.append(line)
                old_count += line.startswith((" ", "-"))
                new_count += line.startswith((" ", "+"))
                if line.startswith("+"):
                    sections[current].append(line[1:])
        return sections

    def test_corrected_patch_keeps_exact_scope_hunks_and_addressable_ids(self):
        raw = (ROOT / "projects/columbo/instrumentation/r03-correlated-v1.patch").read_text()
        sections = self.canonical_hunk_sections(raw)
        self.assertEqual(len(sections), 13)
        job = "\n".join(sections["pkg/controller/job/job_controller.go"])
        self.assertNotIn('"encoding/json"', job)
        self.assertIn("json.Marshal(continuumRecord)", job)
        container = "\n".join(sections["pkg/kubelet/kuberuntime/kuberuntime_container.go"])
        self.assertEqual(container.count("(&kubecontainer.ContainerID{"), 2)
        self.assertNotIn("(kubecontainer.ContainerID{", container)

    def test_patch_contract_rejects_context_only_and_asymmetric_hunks(self):
        header = "diff --git a/file b/file\n--- a/file\n+++ b/file\n"
        fixtures = ["@@ -1,3 +1,3 @@\n a\n b\n c\n",
                    "@@ -18,8 +18,9 @@\n a\n b\n c\n d\n e\n+added\n f\n g\n h\n"]
        for hunk in fixtures:
            with self.subTest(hunk=hunk), self.assertRaises(AssertionError):
                self.canonical_hunk_sections(header + hunk)

    def test_corrected_patch_catalog_separates_failed_old_cohort(self):
        catalog = json.loads((ROOT / "projects/columbo/cases.json").read_bytes())
        record = catalog["correlated_instrumentation"]
        patch_bytes = (ROOT / "projects/columbo/instrumentation/r03-correlated-v1.patch").read_bytes()
        self.assertEqual(record["patch_sha256"], digest(patch_bytes))
        self.assertFalse(record["compiled"])
        self.assertFalse(record["Go_tests_executed"])
        self.assertFalse(record["build_qualified"])
        prior = record["compile_correction"]["previous_patch_attempt"]
        self.assertEqual(prior["patch_sha256"],
                         "9513c4680f1b123b1fda629569653fb6fe121ee73bfbf4d9b37b9965f1abd401")
        self.assertFalse(prior["all_selected_tests_complete"])
        self.assertFalse(prior["nine_component_build_reached"])
        self.assertEqual(prior["passing_packages"],
                         ["pkg/controller", "pkg/scheduler"])
        application = record["application_correction"]
        self.assertEqual(application["previous_patch_attempt"]["patch_sha256"],
                         "0f031d03cd6485d43e4b09612772cb2af302b350c465a2a46bfc7e08de2bb9f2")
        self.assertFalse(application["previous_patch_attempt"]["Go_executed"])
        self.assertFalse(application["previous_patch_attempt"]["tests_reached"])
        self.assertEqual(application["stock_GNU_validation"]["proof_sha256"],
                         "f09edb3010e074819e38f0e63b41679cc02caf51b6dd12c4abc32301982fe4e3")

    def test_correlated_records_bind_actual_result_chain_without_precreate_UID(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _proof, records = correlated_fixture(root)
            result = analysis.analyze(manifest, root)
            self.assertTrue(result["analysis_complete"], result["holds"])
            self.assertFalse(result["qualified"])
            self.assertEqual([x["offset_ns"] for x in result["timings"]],
                             [1000000000, 2000000000, 3000000000, 4000000000, 5000000000, 6000000001])
            self.assertIsNone(records["controller.log"][1]["pod_uid"])
            self.assertEqual(result["correlation"]["create_result"]["line"], 3)
            self.assertEqual(result["correlation"]["container_result"]["line"], 3)

    def test_correlated_failures_and_ambiguous_attempts_cannot_be_repaired(self):
        for change in ("create-failed", "post-start-failed", "container-id", "create-owner",
                       "sync-id", "queue-failed", "precreate-UID", "missing-context",
                       "duplicate-result", "pid", "patch", "missing-protocol",
                       "missing-wall", "nested-field", "attempt-overflow", "negative-wall",
                       "boolean-pid", "scheduler-owner", "foreign-app-container"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof, records = correlated_fixture(root)
                if change == "create-failed":
                    records["controller.log"][2]["success"] = False
                elif change == "post-start-failed":
                    records["kubelet.log"][2].update(success=False, stage="post_start")
                elif change == "container-id":
                    records["kubelet.log"][2]["container_id"] = "containerd://foreign"
                elif change == "create-owner":
                    records["controller.log"][2]["owner_job_uid"] = "foreign"
                elif change == "sync-id":
                    records["kubelet.log"][0]["sync_id"] = 99
                elif change == "queue-failed":
                    records["scheduler.log"][1]["success"] = False
                elif change == "precreate-UID":
                    records["controller.log"][1]["pod_uid"] = "invented"
                elif change == "missing-context":
                    records["controller.log"][1]["reconcile_id"] = 0
                elif change == "duplicate-result":
                    records["kubelet.log"].append(copy.deepcopy(records["kubelet.log"][2]))
                elif change == "pid":
                    records["controller.log"][0]["pid"] = 999
                elif change == "patch":
                    proof["instrumentation_patch_sha256"] = "0" * 64
                elif change == "missing-wall":
                    records["controller.log"][0].pop("wall_ns")
                elif change == "nested-field":
                    records["controller.log"][0]["job_name"] = {"name": "selected"}
                elif change == "attempt-overflow":
                    records["kubelet.log"][2]["container_attempt"] = 4294967296
                elif change == "negative-wall":
                    records["controller.log"][0]["wall_ns"] = -1
                elif change == "boolean-pid":
                    records["controller.log"][0]["pid"] = True
                elif change == "scheduler-owner":
                    records["scheduler.log"][0]["owner_job_uid"] = "foreign"
                elif change == "foreign-app-container":
                    proof["processes"]["app.log"]["container_id"] = "foreign"
                else:
                    manifest.pop("instrumentation_protocol")
                rewrite_correlated(root, manifest, proof, records)
                result = analysis.analyze(manifest, root)
                self.assertFalse(result["analysis_complete"])
                self.assertFalse(result["qualified"])
    def test_correlated_current_cri_fields_are_required_and_exact(self):
        changes = ["absent-cri", "sandbox-conflict", "container-name", "future-container",
                   "sandbox-attempt", "terminal-sandbox", "terminal-attempt", "terminal-name",
                   "terminal-no-sandbox", "stage-no-sandbox", "stage-no-attempt"]
        for key in ("pod_uid", "container_id", "container_name", "container_attempt",
                    "sandbox_id", "sandbox_attempt", "container_inspect_sha256",
                    "sandbox_inspect_sha256"):
            changes.extend(["missing:" + key, "null:" + key, "wrong:" + key])
        for change in changes:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof, records = correlated_fixture(root)
                stage, terminal = records["kubelet.log"][1:]
                if ":" in change:
                    kind, key = change.split(":")
                    if kind == "missing":
                        proof["current_cri"].pop(key)
                    elif kind == "null":
                        proof["current_cri"][key] = None
                    else:
                        proof["current_cri"][key] = (True if key.endswith("attempt") else "foreign")
                elif change == "absent-cri":
                    proof.pop("current_cri")
                elif change == "sandbox-conflict":
                    stage["sandbox_id"] = "foreign"
                elif change == "container-name":
                    terminal["container_name"] = "foreign"
                elif change == "future-container":
                    stage["container_id"] = terminal["container_id"]
                elif change == "sandbox-attempt":
                    stage["sandbox_attempt"] = 1
                elif change == "terminal-sandbox":
                    terminal["sandbox_id"] = "foreign"
                elif change == "terminal-attempt":
                    terminal["container_attempt"] = 1
                elif change == "terminal-name":
                    terminal.pop("container_name")
                elif change == "terminal-no-sandbox":
                    terminal.pop("sandbox_id")
                elif change == "stage-no-sandbox":
                    stage.pop("sandbox_id")
                else:
                    stage.pop("sandbox_attempt")
                rewrite_correlated(root, manifest, proof, records)
                result = analysis.analyze(manifest, root)
                self.assertFalse(result["analysis_complete"], change)
                self.assertFalse(result["qualified"])
                self.assertEqual(len(result["events"]), 9)

    def test_correlated_selected_terminal_conflicts_hold_with_all_raw_operands(self):
        for change in ("post-start", "pre-create", "duplicate", "foreign-id", "foreign-pod",
                       "create-failure", "create-duplicate", "create-job", "queue-failure",
                       "queue-duplicate", "queue-pod", "missing-name", "missing-create",
                       "missing-queue", "pid-spoof", "same-id-other-name", "same-id-other-sync"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                manifest, proof, records = correlated_fixture(root)
                name, index = ("controller.log", 2) if change.startswith("create") else (
                    ("scheduler.log", 1) if change.startswith("queue") else ("kubelet.log", 2))
                extra = copy.deepcopy(records[name][index])
                if change in ("post-start", "pid-spoof"):
                    extra.update(success=False, stage="post_start")
                    if change == "pid-spoof":
                        extra["pid"] = 999
                elif change == "pre-create":
                    extra.update(success=False, stage="pull_image", container_id=None,
                                 container_attempt=None)
                elif change == "foreign-id":
                    extra.update(success=False, stage="post_start", container_id="runtime://other")
                elif change == "foreign-pod":
                    extra.update(success=False, stage="post_start", pod_uid="other")
                elif change == "same-id-other-name":
                    extra.update(success=False, stage="post_start", container_name="other")
                elif change == "same-id-other-sync":
                    extra.update(success=False, stage="post_start", sync_id=23, local_event_id=23)
                elif change == "create-failure":
                    extra.update(success=False, stage="api_create", pod_uid=None, pod_name=None)
                elif change == "create-job":
                    extra.update(success=False, stage="api_create", job_uid="other", pod_uid=None)
                elif change == "queue-failure":
                    extra["success"] = False
                elif change == "queue-pod":
                    extra.update(success=False, pod_uid="other")
                elif change == "missing-name":
                    extra.pop("container_name")
                elif change == "missing-create":
                    name = "controller.log"
                    extra = copy.deepcopy(records[name][2])
                    extra.pop("create_id")
                elif change == "missing-queue":
                    name = "scheduler.log"
                    extra = copy.deepcopy(records[name][1])
                    extra.pop("queue_event_id")
                records[name].append(extra)
                rewrite_correlated(root, manifest, proof, records)
                result = analysis.analyze(manifest, root)
                self.assertFalse(result["analysis_complete"], change)
                self.assertFalse(result["qualified"])
                self.assertEqual(len(result["events"]), 10)
                self.assertEqual(result["events"][-1]["raw"],
                                 "1970-01-01T00:00:07.000000001Z stdout F Start the application")
                self.assertTrue(any(e["raw"].endswith(json.dumps(extra, sort_keys=True))
                                    for e in result["events"]))

    def test_correlated_distinct_attempt_failures_remain_auxiliary(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof, records = correlated_fixture(root)
            create = copy.deepcopy(records["controller.log"][2])
            create.update(create_id=19, local_event_id=19, success=False, stage="api_create",
                          pod_uid=None, pod_name=None)
            records["controller.log"].append(create)
            queue = copy.deepcopy(records["scheduler.log"][1])
            queue.update(queue_event_id=21, local_event_id=21, success=False)
            records["scheduler.log"].append(queue)
            runtime = copy.deepcopy(records["kubelet.log"][2])
            runtime.update(sync_id=23, local_event_id=23, success=False, stage="pull_image",
                           container_id=None, container_attempt=None)
            records["kubelet.log"].append(runtime)
            other_container = copy.deepcopy(records["kubelet.log"][2])
            other_container.update(container_name="other-container", container_id="runtime://other")
            records["kubelet.log"].append(other_container)
            rewrite_correlated(root, manifest, proof, records)
            result = analysis.analyze(manifest, root)
            self.assertTrue(result["analysis_complete"], result["holds"])
            self.assertEqual(len(result["events"]), 13)
            self.assertFalse(result["qualified"])

    def test_correlated_new_sandbox_before_stage_is_observed_not_future_container(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, proof, records = correlated_fixture(root)
            proof["current_cri"].update(sandbox_id="actual-new-sandbox", sandbox_attempt=1)
            for body in records["kubelet.log"][1:]:
                body.update(sandbox_id="actual-new-sandbox", sandbox_attempt=1)
            rewrite_correlated(root, manifest, proof, records)
            result = analysis.analyze(manifest, root)
            self.assertTrue(result["analysis_complete"], result["holds"])
            self.assertFalse(result["qualified"])
            self.assertNotIn("container_id", records["kubelet.log"][1])
            self.assertIsNone(records["controller.log"][1]["pod_uid"])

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

    def test_file_replaced_by_fifo_during_open_is_rejected_before_read(self):
        """A path can change after the initial regular-file check."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "proof"
            path.touch()
            row = {"path": path.name, "bytes": 0, "sha256": digest(b"")}
            open_file = os.open

            def replace_at_open(name, flags):
                self.assertTrue(flags & os.O_NONBLOCK, "refusing to block the test on a FIFO")
                path.rename(root / "original")
                os.mkfifo(path)
                return open_file(name, flags)

            with patch.object(os, "open", side_effect=replace_at_open), \
                    patch.object(os, "read") as read:
                with self.assertRaisesRegex(ValueError, "input replaced at open"):
                    evidence.read_input(root, row, 0)
                read.assert_not_called()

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
        self.assertEqual(analysis.decode('{"finite":1e-7}'), {"finite": 1e-7})
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}', "1e999", b'{"a":[-1e999]}'):
            with self.assertRaises(ValueError):
                analysis.decode(raw)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, _ = fixture(root)
            raw = analysis.encode(manifest)
            path = root / "manifest.json"
            path.write_bytes(raw)
            command = [sys.executable, "-I", "-S", "-B", str(ROOT / "projects/columbo/analysis.py"),
                       "--manifest", str(path), "--sha256", digest(raw)]
            child = subprocess.run(command, cwd=root, capture_output=True, check=False, timeout=5)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(child.stdout, analysis.encode(analysis.analyze(manifest, root)))
            result = json.loads(child.stdout)
            self.assertTrue(result["analysis_complete"])
            self.assertFalse(result["qualified"])
            held = {**manifest, "files": manifest["files"][:-1]}
            raw = analysis.encode(held)
            path.write_bytes(raw)
            child = subprocess.run(command[:-1] + [digest(raw)], cwd=root,
                                   capture_output=True, check=False, timeout=5)
            self.assertEqual(child.returncode, 1, child.stderr)
            self.assertEqual(child.stdout, analysis.encode(analysis.analyze(held, root)))
            self.assertFalse(json.loads(child.stdout)["analysis_complete"])
            child = subprocess.run(command[:-1] + ["0" * 64], cwd=root,
                                   capture_output=True, check=False, timeout=5)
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
