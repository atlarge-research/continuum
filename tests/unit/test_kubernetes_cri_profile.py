"""Synthetic CRI profiles test contracts without qualifying native artifacts."""

# Private transaction boundaries are intentionally fault-injected synchronously.
# Independent literal protocol fixtures intentionally repeat the reviewed check names.
# pylint: disable=protected-access,cell-var-from-loop,duplicate-code

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from modules.software.kubernetes import cri_profile as cri
from tests.unit.scoped_software_fixtures import node


def digest(raw):
    """Hash independent fixture bytes."""
    return hashlib.sha256(raw).hexdigest()


def profile_fixture(root):
    """Write an explicitly synthetic complete candidate and independent record pair."""
    files = []
    for role, name in (
        ("containerd", "containerd"),
        ("runc", "runc"),
        ("shim_runc_v2", "containerd-shim-runc-v2"),
        ("notice", "NOTICE"),
    ):
        source = root / name
        raw = ("synthetic fixture " + role).encode()
        source.write_bytes(raw)
        mode = 420 if role == "notice" else 493
        source.chmod(mode)
        files.append(
            {
                "id": role,
                "role": role,
                "source_path": str(source),
                "destination": ("share/licenses/" if role == "notice" else "bin/") + name,
                "bytes": len(raw),
                "sha256": digest(raw),
                "mode": mode,
            }
        )
    base = [
        {"path": path, "sha256": "a" * 64}
        for path in (
            "/usr/bin/containerd",
            "/usr/bin/runc",
            "/usr/bin/containerd-shim-runc-v2",
            "/usr/lib/systemd/system/containerd.service",
            "/usr/lib/ld.so",
        )
    ]
    spec = {
        "id": "synthetic",
        "cohort": {
            role: {"file_id": role, "version": "synthetic-1", "source_revision": "b" * 40}
            for role in ("containerd", "runc", "shim_runc_v2")
        },
        "guest": {
            "machine": "x86_64",
            "os_release_sha256": "a" * 64,
            "kernel_release": "synthetic-1",
            "kernel_config_sha256": "a" * 64,
            "glibc_version": "2.31",
            "loader": base[-1],
            "base_files": base,
            "cpu_features": ["sse2"],
            "cgroup_mode": "v1",
        },
        "files": files,
        "links": [],
        "handlers": [
            {
                "name": "synthetic-handler",
                "runtime_type": "io.containerd.runc.v2",
                "binary_file_id": "runc",
                "shim_file_id": "shim_runc_v2",
                "pod_annotations": [],
                "container_annotations": [],
            }
        ],
        "provenance": [
            {
                "component": role,
                "source_uri": "https://example.invalid/source",
                "source_revision": "b" * 40,
                "source_archive_sha256": "a" * 64,
                "notice_file_ids": ["notice"],
            }
            for role in ("containerd", "runc", "shim_runc_v2", "synthetic-handler")
        ],
    }
    subject = digest(
        json.dumps(
            spec, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("ascii")
    )
    record = root / "native-log"
    record.write_bytes(b"synthetic; no native execution")
    evidence = {
        "kind": "ContinuumCRINativeQualification",
        "schema_version": 1,
        "subject_sha256": subject,
        "source_revision": "b" * 40,
        "guest": spec["guest"],
        "artifacts": [
            {
                "file_id": role,
                "sha256": row["sha256"],
                "mapped_profile_ids": [role],
                "mapped_base_paths": [],
            }
            for role, row in zip(("containerd", "runc", "shim_runc_v2"), files[:3])
        ],
        "handlers": spec["handlers"],
        "checks": {
            name: "pass"
            for name in (
                "source_and_notices",
                "binary_hashes",
                "guest_base_abi",
                "loader_and_mapped_closure",
                "required_cpu_features",
                "kernel_cgroups",
                "containerd_config_parse",
                "containerd_service_start",
                "cri_ready",
                "default_runc_sandbox",
                "named_handler_probes",
                "bounded_shutdown",
            )
        },
        "records": [
            {
                "id": "native-log",
                "path": str(record),
                "bytes": record.stat().st_size,
                "sha256": digest(record.read_bytes()),
            }
        ],
        "result": "pass",
    }
    evidence_path = root / "evidence.json"
    evidence_path.write_text(json.dumps(evidence))
    evidence_hash = digest(evidence_path.read_bytes())
    review = {
        "kind": "ContinuumCRINativeQualificationReview",
        "schema_version": 1,
        "subject_sha256": subject,
        "evidence_sha256": evidence_hash,
        "review_id": "synthetic-review",
        "producer_identity": "synthetic-producer",
        "reviewer_identity": "synthetic-reviewer",
        "decision": "approved",
        "limitations": ["Synthetic unit fixture only"],
    }
    review_path = root / "review.json"
    review_path.write_text(json.dumps(review))

    def reference(path):
        return {
            "path": str(path),
            "bytes": path.stat().st_size,
            "sha256": digest(path.read_bytes()),
        }

    manifest = {
        "kind": "ContinuumCRIProfile",
        "schema_version": 1,
        "spec": spec,
        "qualification": {"evidence": reference(evidence_path), "review": reference(review_path)},
    }
    path = root / "manifest.json"
    path.write_text(json.dumps(manifest))
    for source in (record, evidence_path, review_path, path):
        source.chmod(0o600)
    option = {"schema_version": 1, "manifest": str(path), "sha256": digest(path.read_bytes())}
    approved = ((subject, evidence_hash, digest(review_path.read_bytes())),)
    return option, manifest, approved


class CRIProfileTests(unittest.TestCase):
    """Detect caller approval, graph drift, broadened paths and activation success on failure."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.option, self.manifest, self.approved = profile_fixture(self.root)

    def admit(self):
        """Admit only this synthetic identity using a scoped test-only source patch."""
        with patch.object(cri, "APPROVED_PROFILE_QUALIFICATIONS", self.approved):
            return cri.admit(self.option)

    def test_empty_source_allowlist_rejects_self_asserted_pass(self):
        """Producer pass and review text cannot grant native installation authority."""
        with self.assertRaisesRegex(ValueError, "approved"):
            cri.admit(self.option)
        profile = self.admit()
        self.assertEqual(profile.subject_sha256, self.approved[0][0])

    def test_non_circular_subject_excludes_only_qualification(self):
        """Qualification locations change the lock hash, while artifacts change the subject."""
        subject = cri.subject_digest(self.manifest["spec"])
        changed = deepcopy(self.manifest)
        changed["qualification"]["review"]["path"] = str(self.root / "other-review")
        self.assertEqual(cri.subject_digest(changed["spec"]), subject)
        self.assertNotEqual(digest(cri.canonical(changed)), digest(cri.canonical(self.manifest)))
        changed["spec"]["handlers"][0]["runtime_type"] = "different.runtime"
        self.assertNotEqual(cri.subject_digest(changed["spec"]), subject)

    def test_opaque_graph_checks_all_artifact_bytes(self):
        """Missing or changed payload rejects before any consumer can receive a profile."""
        payload = self.root / "runc"
        payload.write_bytes(b"wrong")
        with self.assertRaises(ValueError):
            self.admit()
        payload.unlink()
        with self.assertRaises((ValueError, OSError)):
            self.admit()

    def test_source_link_cannot_traverse_an_undeclared_alias(self):
        """An intermediate filesystem alias is not part of the admitted link graph."""
        (self.root / "alias").symlink_to("runc")
        (self.root / "declared-link").symlink_to("alias")
        self.manifest["spec"]["links"] = [{
            "id": "declared-link", "source_path": str(self.root / "declared-link"),
            "destination": "lib/declared-link", "target": "bin/runc"}]
        subject = cri.subject_digest(self.manifest["spec"])
        evidence_path, review_path = self.root / "evidence.json", self.root / "review.json"
        evidence = json.loads(evidence_path.read_bytes())
        review = json.loads(review_path.read_bytes())
        evidence["subject_sha256"] = subject
        evidence_path.write_text(json.dumps(evidence))
        review.update(subject_sha256=subject, evidence_sha256=digest(evidence_path.read_bytes()))
        review_path.write_text(json.dumps(review))
        for name, path in (("evidence", evidence_path), ("review", review_path)):
            self.manifest["qualification"][name].update(
                bytes=path.stat().st_size, sha256=digest(path.read_bytes()))
        manifest_path = self.root / "manifest.json"
        manifest_path.write_text(json.dumps(self.manifest))
        self.option["sha256"] = digest(manifest_path.read_bytes())
        self.approved = ((subject, digest(evidence_path.read_bytes()),
                          digest(review_path.read_bytes())),)
        with self.assertRaisesRegex(ValueError, "link graph"):
            self.admit()

    def test_snapshot_readmission_and_exact_private_bytes(self):
        """Prepare must re-admit and preserve bytes independent of later source drift."""
        scratch = self.root / "scratch"
        scratch.mkdir(mode=0o700)
        with patch.object(cri, "APPROVED_PROFILE_QUALIFICATIONS", self.approved):
            profile = cri.snapshot(self.option, scratch)
        copied = scratch / "cri-profile" / "payload" / "runc"
        expected = copied.read_bytes()
        (self.root / "runc").write_bytes(b"changed after snapshot")
        self.assertEqual(copied.read_bytes(), expected)
        self.assertEqual(copied.stat().st_mode & 0o777, 0o755)
        self.assertEqual(profile.manifest_sha256, self.option["sha256"])
        with patch.object(cri, "APPROVED_PROFILE_QUALIFICATIONS", self.approved):
            with self.assertRaises(ValueError):
                cri.snapshot(self.option, scratch)

    def test_closed_option_and_subject_limits(self):
        """Unknown fields, bool integers and unsafe graph records are errors."""
        for mutation in ("extra", "bool", "escape", "duplicate", "handler", "link"):
            with self.subTest(mutation=mutation):
                value = deepcopy(self.manifest["spec"])
                if mutation == "extra":
                    value["qualified"] = True
                elif mutation == "bool":
                    value["files"][0]["bytes"] = True
                elif mutation == "escape":
                    value["files"][0]["destination"] = "bin/../../escape"
                elif mutation == "duplicate":
                    value["files"].append(deepcopy(value["files"][0]))
                elif mutation == "handler":
                    value["handlers"][0]["name"] = "runc"
                else:
                    value["links"] = [
                        {
                            "id": "cycle",
                            "source_path": str(self.root / "cycle"),
                            "destination": "lib/cycle",
                            "target": "lib/cycle",
                        }
                    ]
                with self.assertRaises(ValueError):
                    cri.validate_spec(value)
        with self.assertRaises(ValueError):
            cri.resolve_option({**self.option, "qualified": True})

    def test_full_config_keeps_stock_semantics_and_private_state(self):
        """Opt-in changes only the reviewed config fields and never the stock file."""
        profile = self.admit()
        source = (
            Path(__file__).resolve().parents[2] / "resource_manager/kubernetes/cloud/config.toml"
        )
        original = source.read_bytes()
        config = cri.render_config(original, profile, "127.0.0.1:5000", "pause@sha256:" + "a" * 64)
        import tomllib  # pylint: disable=import-outside-toplevel,import-error

        parsed = tomllib.loads(config.decode())
        self.assertEqual(parsed["grpc"]["address"], "/run/containerd/containerd.sock")
        self.assertEqual(parsed["root"], cri.paths(profile.subject_sha256)["persistent_root"])
        runtime = parsed["plugins"]["io.containerd.grpc.v1.cri"]["containerd"]
        self.assertEqual(runtime["default_runtime_name"], "runc")
        self.assertTrue(runtime["runtimes"]["runc"]["options"]["SystemdCgroup"])
        self.assertEqual(set(runtime["runtimes"]), {"runc", "synthetic-handler"})
        self.assertEqual(source.read_bytes(), original)

    def activation_fixture(self, profile):
        """Construct independent Linux observations without invoking a guest or artifact."""
        guest = SimpleNamespace(
            vm_id=1,
            name="cloud1_runner",
            uuid=str(UUID(int=1)),
            ip="192.168.100.2",
            owner_id="local",
            overlay_path=self.root / "overlay",
            cloud_init_path=self.root / "seed",
        )
        context = SimpleNamespace(
            selection=SimpleNamespace(id="k8s", config={"cri_profile": self.option}),
            targets=((None, guest),),
            evidence_root=self.root,
        )
        stock = (
            Path(__file__).resolve().parents[2] / "resource_manager/kubernetes/cloud/config.toml"
        ).read_bytes()
        request = cri._request(
            profile, context, guest, stock, "127.0.0.1:5000", "pause@sha256:" + "a" * 64
        )

        def file(path, kind="regular", sha="a" * 64, mode=420):
            return {
                "path": path,
                "type": kind,
                "uid": None if kind == "absent" else 0,
                "gid": None if kind == "absent" else 0,
                "mode": None if kind == "absent" else mode,
                "bytes": 1 if kind == "regular" else None,
                "sha256": sha if kind == "regular" else None,
                "target": None,
            }

        service = {
            "unit": "containerd.service",
            "fragment": file("/usr/lib/systemd/system/containerd.service"),
            "dropins": [],
            "active_state": "active",
            "sub_state": "running",
            "pid": 100,
            "start_ticks": 200,
            "executable": file("/usr/bin/containerd", mode=493),
            "exec_start": ["/usr/bin/containerd"],
            "path": "/usr/bin:/bin",
        }
        prior = {
            "boot_id": str(UUID(int=2)),
            "footprint": profile.spec["guest"],
            "service": service,
            "config": file("/etc/containerd/config.toml", sha=request["stock_hash"]),
            "socket": file("/run/containerd/containerd.sock", "socket", mode=432),
            "empty_runtime": True,
            "cri": {},
            "mapped_files": [],
            "profile_files": [
                {
                    "id": row["id"],
                    "state": file(request["layout"]["prefix"] + "/" + row["destination"], "absent"),
                }
                for row in profile.spec["files"]
            ],
            "markers": {"owner": None, "receipt": None, "active": None},
            "package_version": "1.7.27-1",
            "admin_exists": False,
            "domain_uuid": guest.uuid,
        }
        request["prior"] = deepcopy(prior)
        after = deepcopy(prior)
        layout = request["layout"]
        containerd = profile.spec["files"][0]
        after["service"].update(
            executable=file(
                layout["prefix"] + "/bin/containerd", sha=containerd["sha256"], mode=493
            ),
            exec_start=[layout["prefix"] + "/bin/containerd", "--config", layout["config"]],
            path=layout["prefix"] + "/bin",
            dropins=[file(layout["dropin"], sha=digest(cri._dropin(request)))],
        )
        after["config"] = file(layout["config"], sha=request["config_hash"])
        after["control_records"] = {}
        for state in (after["config"], after["service"]["dropins"][0]):
            after["control_records"][state["path"]] = self.control_record(state)
        after["profile_files"] = []
        for row in profile.spec["files"]:
            state = file(
                layout["prefix"] + "/" + row["destination"], sha=row["sha256"], mode=row["mode"]
            )
            state["bytes"] = row["bytes"]
            after["profile_files"].append({"id": row["id"], "state": state})
        after["mapped_files"] = [
            {"path": layout["prefix"] + "/bin/containerd", "sha256": containerd["sha256"]}
        ]
        runtimes = {}
        for name in ("runc", "synthetic-handler"):
            runtimes[name] = {
                "runtimeType": "io.containerd.runc.v2",
                "options": {"BinaryName": layout["prefix"] + "/bin/runc", "SystemdCgroup": True},
            }
        after["cri"] = {
            "config": {
                "sandboxImage": request["pause"],
                "registry": {
                    "mirrors": {
                        request["authority"]: {"endpoint": ["http://" + request["authority"]]}
                    }
                },
                "containerd": {"runtimes": runtimes, "defaultRuntimeName": "runc"},
            },
            "status": {"conditions": [{"type": "RuntimeReady", "status": True}]},
        }
        candidate = {
            "files": [row["state"] for row in after["profile_files"]],
            "config": after["config"],
            "dropin": after["service"]["dropins"][0],
            "profile_root": layout["prefix"],
            "persistent_root": layout["persistent_root"],
            "runtime_state": layout["runtime_state"],
            "handlers_sha256": digest(cri.canonical(profile.spec["handlers"])),
        }
        return request, prior, after, candidate, context, guest

    @staticmethod
    def control_record(state):
        """Construct explicit guest-root metadata without creating privileged local files."""
        ancestors = []
        for parent in Path(state["path"]).parents:
            ancestors.append({"path": str(parent), "type": "directory", "uid": 0, "gid": 0,
                              "mode": 493, "bytes": None, "sha256": None, "target": None})
        return {"state": deepcopy(state), "nlink": 1, "ancestors": ancestors}

    def committed_observation(self, request, observed, candidate):
        """Provide payload and filesystem identity for all three approved marker paths."""
        receipt = cri._new_receipt(request)
        receipt.update(kind="ContinuumCRIActivation", status="committed", candidate=candidate,
                       observed=cri._observation_record(observed, request))
        owner = cri._owner_marker(request)
        observed["markers"] = {"owner": owner, "receipt": receipt, "active": {
            **owner, "kind": "ContinuumCRIProfileActive",
            "activation_receipt_sha256": digest(cri.canonical(receipt))}}
        for name, payload in observed["markers"].items():
            raw = cri.canonical(payload)
            state = {"path": request["layout"][name], "type": "regular", "uid": 0, "gid": 0,
                     "mode": 384, "bytes": len(raw), "sha256": digest(raw), "target": None}
            observed["control_records"][state["path"]] = self.control_record(state)
        return receipt

    def predecessor_evidence(self, context, receipt, name="predecessor"):
        """Use the existing typed predecessor and its real private per-module file layout."""
        from modules.runtime_dispatch import (  # pylint: disable=import-outside-toplevel
            RetainedSoftwareEvidence,
        )
        root = self.root / name
        root.mkdir(mode=0o700)
        (root / "software").mkdir(mode=0o700)
        module = root / "software/module-0"
        module.mkdir(mode=0o700)
        path = module / "cri-1.json"
        path.write_bytes(cri.canonical(receipt))
        path.chmod(0o600)
        prior_module = SimpleNamespace(id=context.selection.id,
                                       descriptor=SimpleNamespace(name="kubernetes"))
        return RetainedSoftwareEvidence(
            SimpleNamespace(experiment=SimpleNamespace(software=(prior_module,))),
            SimpleNamespace(guests=tuple(guest for _resource, guest in context.targets)),
            root, "a" * 64, None, "127.0.0.1:5000")

    def test_live_control_metadata_and_ancestors_are_mandatory(self):
        """Matching config/drop-in bytes cannot authorize writable or foreign controls."""
        profile = self.admit()
        request, _prior, observed, candidate, _context, _guest = self.activation_fixture(profile)
        receipt = self.committed_observation(request, observed, candidate)
        for name in ("config", "dropin"):
            for mutation in ("owner", "mode", "symlink", "parent"):
                with self.subTest(name=name, mutation=mutation):
                    changed = deepcopy(observed)
                    state = (changed["config"] if name == "config"
                             else changed["service"]["dropins"][0])
                    control = changed["control_records"][state["path"]]
                    if mutation == "owner":
                        state.update(uid=1001, gid=1001)
                    elif mutation == "mode":
                        state["mode"] = 438  #0666
                    elif mutation == "symlink":
                        state.update(type="symlink", target="elsewhere", bytes=None, sha256=None)
                    else:
                        control["ancestors"][0]["type"] = "symlink"
                        control["ancestors"][0]["target"] = "foreign-directory"
                    control["state"] = deepcopy(state)
                    with self.assertRaises(ValueError):
                        cri._verify_live(changed, request, receipt)

    def test_marker_files_require_no_follow_root_identity(self):
        """Identical owner/action JSON cannot hide symlink, hardlink or permission drift."""
        profile = self.admit()
        request, _prior, observed, candidate, _context, _guest = self.activation_fixture(profile)
        receipt = self.committed_observation(request, observed, candidate)
        for name in ("owner", "receipt", "active"):
            for mutation in ("symlink", "owner", "mode", "links", "parent"):
                with self.subTest(name=name, mutation=mutation):
                    changed = deepcopy(observed)
                    control = changed["control_records"][request["layout"][name]]
                    if mutation == "symlink":
                        control["state"].update(type="symlink", target="matching-json",
                                                bytes=None, sha256=None)
                    elif mutation == "owner":
                        control["state"].update(uid=1001, gid=1001)
                    elif mutation == "mode":
                        control["state"]["mode"] = 438
                    elif mutation == "links":
                        control["nlink"] = 2
                    else:
                        control["ancestors"][0]["mode"] = 511
                    with self.assertRaises(ValueError):
                        cri._check_markers(changed, request, receipt)

    def test_runtime_retained_uses_authoritative_predecessor_transaction(self):
        """The real callback rejects a current transaction that replaced its typed predecessor."""
        from contextlib import ExitStack  # pylint: disable=import-outside-toplevel
        from modules.software.kubernetes import runtime  # pylint: disable=import-outside-toplevel
        profile = self.admit()
        for changed_action in (True, False):
            with self.subTest(changed_action=changed_action), ExitStack() as stack:
                (request, _prior, observed, candidate,
                 context, guest) = self.activation_fixture(profile)
                original = self.committed_observation(request, observed, candidate)
                predecessor = self.predecessor_evidence(
                    context, original, "prior-" + str(changed_action))
                if changed_action:
                    request["provider_action_uuid"] = str(UUID(int=999))
                    self.committed_observation(request, observed, candidate)
                context.selection.config["kube_version"] = "v1.27.0"
                resource = SimpleNamespace(vm_id=1, tier="cloud", tags={"role": "controller"})
                context.targets = ((resource, guest),)
                context.evidence_root = self.root / ("current-" + str(changed_action))
                context.evidence_root.mkdir(mode=0o700)
                context.scratch = self.root / "scratch"
                context.ssh_key, context.known_hosts = self.root / "key", self.root / "known_hosts"
                context.images, context.flannel_source = (), None
                context.runner = object()
                assets = SimpleNamespace(
                    authority=request["authority"], software_repository=request["authority"],
                    flannel_manifest="unused",
                    image=lambda _role: SimpleNamespace(immutable_ref=request["pause"]))

                def query(_context, _guest, arguments, **_kwargs):
                    if "config" in arguments:
                        return ["https://" + guest.ip + ":6443"]
                    if "version" in arguments:
                        return [json.dumps({key: {"gitVersion": "v1.27.0"}
                                            for key in ("clientVersion", "serverVersion")})]
                    if "nodes" in arguments:
                        row = node(guest.name.replace("_", ""), guest.ip)
                        row["status"]["nodeInfo"] = {"kubeletVersion": "v1.27.0"}
                        return [json.dumps({"items": [row]})]
                    raise AssertionError("unexpected stock read-only query")

                for module, name, value in (
                    (cri, "admit", lambda _option: profile),
                    (cri, "_probe", lambda *_args: observed),
                    (cri, "snapshot", lambda *_args: self.fail("retained prepare is forbidden")),
                    (runtime, "retained_kubernetes_assets", lambda *_args, **_kwargs: assets),
                    (runtime, "retained_query", query),
                    (runtime, "_check_guest_images",
                     lambda *_args, modern=False: self.assertFalse(modern)),
                    (runtime, "_check_installed_pods", lambda *_args, **_kw: None),
                ):
                    stack.enter_context(patch.object(module, name, value))
                if changed_action:
                    with self.assertRaises(ValueError):
                        runtime.verify_retained(context, predecessor)
                    self.assertFalse((context.evidence_root / "cri-retained-1.json").exists())
                else:
                    runtime.verify_retained(context, predecessor)
                    verified = json.loads(
                        (context.evidence_root / "cri-retained-1.json").read_bytes())
                    self.assertEqual(
                        verified["provider_action_uuid"], original["provider_action_uuid"])

    def test_activation_failure_never_restores_or_commits(self):
        """Failure at each external operation retains the primary and prevents later actions."""
        profile = self.admit()
        request, prior, after, candidate, _context, _guest = self.activation_fixture(profile)
        from contextlib import ExitStack  # pylint: disable=import-outside-toplevel

        for failed in ("stage", "dropin", "restart", "verify", None):
            with self.subTest(failed=failed), ExitStack() as stack:
                events, receipts, markers = [], [], []
                primary = RuntimeError("synthetic " + str(failed))

                def effect(name, result=None):
                    def run(*_args):
                        events.append(name)
                        if failed == name:
                            raise primary
                        return result

                    return run

                for name, value in {
                    "_guest_collect": lambda *_args: deepcopy(prior),
                    "_guest_stage": effect("stage"),
                    "_guest_dropin": effect("dropin"),
                    "_guest_restart": effect("restart"),
                    "_guest_verify": effect("verify", after),
                    "_candidate": lambda *_args: deepcopy(candidate),
                    "_persist_receipt": lambda _req, _dir, row, _owned: (
                        cri.validate_receipt(row),
                        receipts.append(deepcopy(row)),
                    ),
                    "_publish_marker": lambda _path, raw: markers.append(json.loads(raw)),
                    "_sync": lambda *_a: None,
                }.items():
                    stack.enter_context(patch.object(cri, name, value))
                if failed is None:
                    result = cri._activate(request, profile, self.root)
                    self.assertEqual(result["status"], "committed")
                    self.assertEqual(len(markers), 1)
                    self.assertEqual(events, ["stage", "dropin", "restart", "verify"])
                else:
                    with self.assertRaises(RuntimeError) as raised:
                        cri._activate(request, profile, self.root)
                    self.assertIs(raised.exception, primary)
                    self.assertEqual(events[-1], failed)
                    self.assertEqual(markers, [])
                    self.assertEqual(receipts[-1]["primary"]["message"], str(primary))
                    self.assertEqual(
                        receipts[-1]["status"],
                        "failed_before_activation" if failed == "stage" else "failed_uncertain",
                    )
                    self.assertFalse(receipts[-1]["restoration"]["attempted"])

    def test_live_config_and_owned_retained_commit_are_both_required(self):
        """Matching artifact hashes cannot hide foreign ownership or effective config drift."""
        profile = self.admit()
        request, _prior, observed, candidate, context, _guest = self.activation_fixture(profile)
        receipt = self.committed_observation(request, observed, candidate)
        cri._verify_live(observed, request, receipt)
        cri._check_markers(observed, request, receipt)
        assets = SimpleNamespace(
            authority=request["authority"],
            image=lambda _role: SimpleNamespace(immutable_ref=request["pause"]),
        )
        predecessor = self.predecessor_evidence(context, receipt)
        with patch.object(cri, "admit", return_value=profile), patch.object(
            cri, "_probe", return_value=observed
        ), patch.object(
            cri, "snapshot", side_effect=AssertionError("retained prepare is forbidden")
        ):
            cri.verify_existing(context, lambda *_args: None, assets, predecessor)
        self.assertEqual(
            json.loads((self.root / "cri-retained-1.json").read_bytes())["status"], "verified"
        )
        changed = deepcopy(observed)
        changed["markers"]["owner"]["provider_action_uuid"] = str(UUID(int=10))
        with self.assertRaises(ValueError):
            cri._check_markers(changed, request, receipt)
        changed = deepcopy(observed)
        changed["service"]["path"] += ":/usr/bin"
        with self.assertRaises(ValueError):
            cri._verify_live(changed, request, receipt)
        with self.assertRaises(ValueError):
            cri.validate_receipt({**receipt, "qualified": True})


if __name__ == "__main__":
    unittest.main()
