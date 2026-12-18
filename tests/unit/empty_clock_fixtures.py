"""Synthetic event chains, provenance and owner clock observations for offline replay."""

import base64
import hashlib
import json

from modules.benchmarks import analysis


def digest(raw):
    """Identify exact bytes in the manifest and proof."""
    return hashlib.sha256(raw).hexdigest()


def fixture(root):
    """Write six explicitly bound events for one completed Pod."""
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
            "event": code, **current, "node_uid": "node", "boot_id": "boot",
            "source_sha256": "a" * 64})
    save_proof(root, manifest, proof)
    return manifest, proof


def save_proof(root, manifest, proof):
    """Persist the current proof and update its manifest reference."""
    raw = (json.dumps(proof, sort_keys=True) + "\n").encode()
    (root / "proof.json").write_bytes(raw)
    manifest["proof"] = {"path": "proof.json", "bytes": len(raw), "sha256": digest(raw)}


def correlated_fixture(root):
    """Synthetic versioned records matching the proposed Go scalar JSON contract."""
    manifest, proof = fixture(root)
    manifest.update(instrumentation_protocol="r03-correlated-v1",
                    instrumentation_patch_sha256="b" * 64)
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
        ("app.log", "application", [
            "1970-01-01T00:00:07.000000001Z stdout F Start the application"])]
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
            proof["associations"].append({"file": name, "line": line,
                "raw_sha256": digest(text.encode()),
                "event": entry["event"] if isinstance(entry, dict) else "application",
                **proof["current"], "node_uid": "node", "boot_id": "boot",
                "source_sha256": "a" * 64})
    save_proof(root, manifest, proof)
    return manifest, proof, records


def rewrite_correlated(root, manifest, proof, records):
    """Reseal changed records so the analyzer reaches the intended failure."""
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


def observation(clock_id='clock', node='node', boot='boot'):
    """Finite causal samples deliberately carry broad absolute uncertainty."""
    rows = []
    for index in range(10):
        wall = index*1000000000
        rows.append({'request': json.dumps({'action': 'sample', 'id': index})+'\n',
            'before_ns': wall+100, 'after_ns': wall+200000100,
            'response': json.dumps({'type': 'sample', 'id': index,
                                   'wall_ns': wall, 'boot_id': boot})+'\n'})
    ready = {'type': 'ready', 'boot_id': boot, 'armed': True, 'wall_ns': 0}
    final = {'type': 'stopped', 'id': 10, 'boot_id': boot, 'step_free': True,
             'samples': 10, 'wall_ns': 10000000000}
    return {'protocol': 'r03-causal-envelope-v1', 'run_id': 'synthetic-only',
            'clock_id': clock_id, 'node_uid': node, 'boot_id': boot,
            'reference': {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': 'owner-boot'},
            'observer_source_sha256': analysis.CAUSAL_OBSERVER_SHA256, 'samples': rows,
            'ready': ready, 'ready_raw': json.dumps(ready)+'\n',
            'final': final, 'final_raw': json.dumps(final)+'\n',
            'stop_request': '{"action":"stop","id":10}\n',
            'owner_boot_id_after': 'owner-boot',
            'returncode': 0, 'stderr': '', 'errors': [], 'partial_stdout_b64': '',
            'remote_exit': 'normal_foreground_stop'}


def causal_fixture(root):
    """Place the worker on a separate guest and bind both clock streams."""
    manifest, proof, _records = correlated_fixture(root)
    worker_files = set()
    for row in manifest['files']:
        if row['component'] in ('kubelet', 'application'):
            row.update(clock_id='worker', node_uid='worker', boot_id='worker-boot')
            worker_files.add(row['path'])
    for row in proof['associations']:
        if row['file'] in worker_files:
            row.update(node_uid='worker', boot_id='worker-boot')
    proof['clock_protocol'] = 'r03-causal-envelope-v1'
    proof['clock_files'] = {}
    for clock_id, node, boot in (('clock', 'node', 'boot'), ('worker', 'worker', 'worker-boot')):
        raw = analysis.encode(observation(clock_id, node, boot))
        path = clock_id+'.json'
        (root/path).write_bytes(raw)
        proof['clock_files'][clock_id] = {'path': path, 'bytes': len(raw),
                                         'sha256': analysis.sha(raw)}
    log = (root/'app.log').read_bytes()
    read = {'boot_id': 'worker-boot',
            'path': '/var/log/pods/default_empty-1-abc_pod-uid/empty-1/0.log',
            'bytes': len(log), 'sha256': analysis.sha(log), 'device': 1, 'inode': 2,
            'data': base64.b64encode(log).decode()}
    proof['clock_start'] = {'owner_before_ns': 7300000000, 'owner_after_ns': 7400000000}
    for name, raw in (('log', log), ('read', analysis.encode(read))):
        path = 'start-'+name+'.json'
        (root/path).write_bytes(raw)
        proof['clock_start'][name] = {'path': path, 'bytes': len(raw), 'sha256': analysis.sha(raw)}
    save_proof(root, manifest, proof)
    return manifest, proof
