"""Offline whole-provider monitoring admission, preparation and observed identity checks."""

from copy import deepcopy
from dataclasses import replace
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import UUID

from infrastructure.ansible import AnsibleRunner
from infrastructure.oci_image_identity import BlobDescriptor, ImageIdentity, LeafManifest
from infrastructure.pinned_image_registry import OwnedRegistry, StagedImage
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.resolve_experiment import resolve_experiment
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.runtime_dispatch import SoftwareContext
from resource_manager.owned_plan import build_plan
from tests.unit.test_observability_assets import source_fixture

ROOT = Path(__file__).resolve().parents[2]
CASE = ROOT / "configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml"


def observation_fixture(refs):
    """Observed Kubernetes API shapes, with independent finite replica/image expectations."""
    objects, nodes = [], []
    for index, name in enumerate(("cloud1runner", "cloud2runner"), 1):
        nodes.append(
            {
                "metadata": {"name": name},
                "status": {
                    "addresses": [{"type": "InternalIP", "address": f"192.0.2.{index}"}],
                    "conditions": [{"type": "Ready", "status": "True"}],
                },
            }
        )
    counter = iter(range(10, 200))

    def metadata(kind, name, owner=None):
        row = {"name": name, "namespace": "monitoring", "uid": str(UUID(int=next(counter)))}
        if owner:
            row["ownerReferences"] = [
                {
                    "kind": owner["kind"],
                    "uid": owner["metadata"]["uid"],
                    "name": owner["metadata"]["name"],
                    "controller": True,
                }
            ]
        return {"kind": kind, "metadata": row}

    workloads = (
        ("Deployment", "grafana", 1, {"grafana": "grafana"}),
        (
            "Deployment",
            "blackbox-exporter",
            1,
            {
                "blackbox-exporter": "blackbox-exporter",
                "module-configmap-reloader": "configmap-reload",
                "kube-rbac-proxy": "kube-rbac-proxy",
            },
        ),
        (
            "Deployment",
            "kube-state-metrics",
            1,
            {
                "kube-state-metrics": "kube-state-metrics",
                "kube-rbac-proxy-main": "kube-rbac-proxy",
                "kube-rbac-proxy-self": "kube-rbac-proxy",
            },
        ),
        (
            "Deployment",
            "prometheus-operator",
            1,
            {"prometheus-operator": "prometheus-operator", "kube-rbac-proxy": "kube-rbac-proxy"},
        ),
        ("Deployment", "prometheus-adapter", 2, {"prometheus-adapter": "prometheus-adapter"}),
        (
            "Prometheus",
            "k8s",
            2,
            {"prometheus": "prometheus", "config-reloader": "prometheus-config-reloader"},
        ),
        (
            "Alertmanager",
            "main",
            3,
            {"alertmanager": "alertmanager", "config-reloader": "prometheus-config-reloader"},
        ),
        (
            "DaemonSet",
            "node-exporter",
            2,
            {"node-exporter": "node-exporter", "kube-rbac-proxy": "kube-rbac-proxy"},
        ),
    )
    for kind, name, replicas, roles in workloads:
        root = metadata(kind, name)
        root["spec"] = {"replicas": replicas}
        root["status"] = {
            "readyReplicas": replicas,
            "availableReplicas": replicas,
            "desiredNumberScheduled": replicas,
            "numberReady": replicas,
            "updatedNumberScheduled": replicas,
        }
        objects.append(root)
        owner = root
        if kind in {"Prometheus", "Alertmanager"}:
            owner = metadata(
                "StatefulSet",
                "prometheus-k8s" if kind == "Prometheus" else "alertmanager-main",
                root,
            )
            owner.update(spec={"replicas": replicas}, status={"readyReplicas": replicas})
            objects.append(owner)
        elif kind == "Deployment":
            owner = metadata("ReplicaSet", name + "-current", root)
            objects.append(owner)
        for index in range(replicas):
            pod = metadata("Pod", name + "-" + str(index), owner)
            node = "cloud1runner" if kind == "DaemonSet" and index == 0 else "cloud2runner"
            pod["spec"] = {
                "nodeName": node,
                "containers": [
                    {"name": container, "image": refs[role]} for container, role in roles.items()
                ],
            }
            placement = (
                ["cloud1runner", "cloud2runner"] if kind == "DaemonSet" else ["cloud2runner"]
            )
            affinity = {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {
                                "matchExpressions": [
                                    {
                                        "key": "kubernetes.io/hostname",
                                        "operator": "In",
                                        "values": placement,
                                    }
                                ]
                            }
                        ]
                    }
                }
            }
            pod["spec"]["affinity"] = affinity
            if name == "prometheus-operator":
                pod["spec"]["containers"][0]["args"] = [
                    "--prometheus-config-reloader=" + refs["prometheus-config-reloader"]
                ]
            pod["status"] = {
                "phase": "Running",
                "containerStatuses": [
                    {
                        "name": container,
                        "imageID": refs[role],
                        "ready": True,
                        "state": {"running": {}},
                    }
                    for container, role in roles.items()
                ],
            }
            if kind in {"Prometheus", "Alertmanager"}:
                pod["spec"]["initContainers"] = [
                    {"name": "init-config-reloader", "image": refs["prometheus-config-reloader"]}
                ]
                pod["status"]["initContainerStatuses"] = [
                    {
                        "name": "init-config-reloader",
                        "imageID": refs["prometheus-config-reloader"],
                        "state": {"terminated": {"exitCode": 0}},
                    }
                ]
            objects.append(pod)
            desired = deepcopy(pod["spec"])
            desired.pop("nodeName")
            if kind in {"Prometheus", "Alertmanager"}:
                root["spec"].update(
                    image=refs["prometheus" if kind == "Prometheus" else "alertmanager"],
                    affinity=affinity,
                )
                owner["spec"]["template"] = {"spec": desired}
            else:
                root["spec"]["template"] = {"spec": desired}
            if kind == "DaemonSet":
                # Kubernetes v1.27 replaces the Pod's required affinity after selecting
                # eligible nodes from the unchanged DaemonSet template.
                pod["spec"]["affinity"] = {
                    "nodeAffinity": {
                        "requiredDuringSchedulingIgnoredDuringExecution": {
                            "nodeSelectorTerms": [
                                {
                                    "matchFields": [
                                        {
                                            "key": "metadata.name",
                                            "operator": "In",
                                            "values": [node],
                                        }
                                    ]
                                }
                            ],
                        },
                    },
                }
    return {
        "nodes": {"items": nodes},
        "objects": {"items": objects},
        "version": {"serverVersion": {"major": "1", "minor": "27", "gitVersion": "v1.27.0"}},
    }


class ObservabilityRuntimeTests(unittest.TestCase):
    def setUp(self):
        name = "modules.software.observability.runtime"
        self.assertIsNotNone(importlib.util.find_spec(name), "module-owned runtime is missing")
        self.runtime = importlib.import_module(name)
        self.experiment = resolve_experiment(CASE)
        self.plan = build_plan(self.experiment)
        self.selection = self.experiment.software[-1]
        self.actions = tuple(
            a for a in self.plan.phases[1].actions if a.owner.id == self.selection.id
        )
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.guests = tuple(
            GuestBinding(
                vm.vm_id,
                "local",
                "runner",
                f"cloud{vm.vm_id}_runner",
                str(UUID(int=vm.vm_id)),
                f"192.0.2.{vm.vm_id}",
                self.root / "overlay",
                self.root / "seed",
            )
            for vm in self.experiment.infrastructure.resources[:2]
        )
        self.forwards = RegistryForwards(
            OwnedRegistry(
                "127.0.0.1:5000",
                "127.0.0.1:5000",
                "a" * 64,
                True,
                "b" * 32,
            ),
            self.guests,
            (),
        )
        declarations = tuple(
            i
            for i in self.plan.phases[1].images
            if i.owner == "software.module:" + self.selection.id
        )
        self.staged = tuple(
            StagedImage(
                image.local_name,
                "127.0.0.1:5000/" + image.local_name + "@" + image.source_digest,
                ImageIdentity(
                    LeafManifest(
                        image.source_digest,
                        BlobDescriptor(image.expected_config_digest, 1, "config"),
                        (),
                    ),
                    "linux/amd64",
                ),
                ((image.owner, image.role),),
            )
            for image in declarations
        )
        self.refs = {d.role: s.immutable_ref for d, s in zip(declarations, self.staged)}
        self.runner = mock.Mock(spec=AnsibleRunner)
        (self.root / "scratch").mkdir(mode=0o700)
        (self.root / "evidence").mkdir(mode=0o700)
        self.context = SoftwareContext(
            self.selection,
            self.actions,
            ((self.experiment.infrastructure.resources[0], self.guests[0]),),
            self.runner,
            self.root / "key",
            self.root / "known",
            self.root / "scratch",
            declarations,
            self.staged,
            self.forwards,
            None,
            self.root / "evidence",
        )

    def test_pure_preflight_requires_exact_bound_provider_and_empty_base_recipe(self):
        self.runtime.preflight(self.experiment, self.plan, self.selection, self.actions)
        self.assertEqual(self.runtime.base_recipe(self.selection, "127.0.0.1:5000").playbooks, ())
        for assigned in ((1,), (2,), (1, 2, 3)):
            with self.subTest(assigned=assigned), self.assertRaises(ValueError):
                self.runtime.preflight(
                    self.experiment,
                    self.plan,
                    replace(self.selection, assigned_vm_ids=assigned),
                    self.actions,
                )
        changed = replace(self.experiment, capability_bindings=())
        with self.assertRaises(ValueError):
            self.runtime.preflight(changed, self.plan, self.selection, self.actions)
        self.runner.run_command.assert_not_called()

    def test_prepare_uses_forwarded_workers_and_persists_download_failure_without_guest_queries(
        self,
    ):
        primary = RuntimeError("download failed")
        with (
            mock.patch.object(self.runtime.assets, "fetch_source", side_effect=primary),
            self.assertRaises(RuntimeError) as failure,
        ):
            self.runtime.prepare(self.context)
        self.assertIs(failure.exception, primary)
        self.runner.run_command.assert_not_called()
        receipt = json.loads((self.context.evidence_root / "preparation.json").read_bytes())
        self.assertEqual(receipt["status"], "failed")
        self.assertIn("download failed", receipt["failure"])

    def test_missing_or_changed_staged_forward_identity_precedes_download(self):
        for context in (
            replace(self.context, staged_images=self.staged[:-1]),
            replace(self.context, forwards=replace(self.forwards, guests=self.guests[:1])),
        ):
            with (
                mock.patch.object(self.runtime.assets, "fetch_source") as download,
                self.assertRaises(ValueError),
            ):
                self.runtime.prepare(context)
            download.assert_not_called()

    def test_forwarded_worker_must_be_a_typed_admitted_guest(self):
        fake = SimpleNamespace(**vars(self.guests[1]))
        context = replace(
            self.context, forwards=replace(self.forwards, guests=(self.guests[0], fake))
        )
        with self.assertRaises(ValueError):
            self.runtime._bindings(context)

    def prepared_fixture(self):
        files, _tags = source_fixture()
        source_files = {
            name: {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
            for name, raw in files.items()
        }
        inventory = self.runtime.assets.manifest_inventory(files)
        with (
            mock.patch.object(self.runtime.assets, "SOURCE_FILES", source_files),
            mock.patch.object(self.runtime.assets, "SOURCE_OBJECTS", inventory),
            mock.patch.object(self.runtime.assets, "fetch_source", return_value=b"fixture"),
            mock.patch.object(self.runtime.assets, "read_archive", return_value=files),
        ):
            prepared = self.runtime.prepare(self.context)
        return prepared

    def test_prepare_and_after_action_keep_controller_only_transport_and_durable_failure(self):
        prepared = self.prepared_fixture()
        self.runner.run_command.assert_not_called()
        inventory = prepared.inventories[0]["all"]
        self.assertTrue(inventory["vars"]["rm_k8s_observability_prepared_source"])
        hosts = inventory["children"]["cloudcontroller"]["hosts"]
        self.assertEqual(set(hosts), {"vm_1"})
        self.assertEqual(hosts["vm_1"]["ansible_host"], "192.0.2.1")
        snapshot = observation_fixture(self.refs)
        snapshot["objects"]["items"][0]["status"]["readyReplicas"] = 0

        def response(argv, **_kwargs):
            key = "version" if "version" in argv else "nodes" if "nodes" in argv else "objects"
            return [json.dumps(snapshot[key])], []

        self.runner.run_command.side_effect = response
        with (
            mock.patch.object(self.runtime, "_READY_SECONDS", 0),
            self.assertRaisesRegex(TimeoutError, "replicas"),
        ):
            prepared.after_action(0)
        self.assertTrue((self.context.evidence_root / "objects.response.json").is_file())
        receipt = json.loads((self.context.evidence_root / "verification.json").read_bytes())
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["snapshot"], snapshot)
        for call in self.runner.run_command.call_args_list:
            argv = call.args[0]
            self.assertTrue(argv[argv.index("--") + 1].endswith("@192.0.2.1"))

    def test_after_action_polls_only_pending_readiness_and_preserves_both_attempts(self):
        prepared = self.prepared_fixture()
        complete = observation_fixture(self.refs)
        pending = deepcopy(complete)
        pending["objects"]["items"][0]["status"]["readyReplicas"] = 0

        def response(argv, **_kwargs):
            key = "version" if "version" in argv else "nodes" if "nodes" in argv else "objects"
            snapshot = pending if self.runner.run_command.call_count <= 3 else complete
            return [json.dumps(snapshot[key])], []

        self.runner.run_command.side_effect = response
        with mock.patch.object(self.runtime.time, "sleep") as sleep:
            prepared.after_action(0)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(self.runner.run_command.call_count, 6)
        self.assertTrue(
            (self.context.evidence_root / "observations/000/objects.response.json").exists()
        )
        self.assertTrue(
            (self.context.evidence_root / "observations/001/objects.response.json").exists()
        )
        receipt = json.loads((self.context.evidence_root / "verification.json").read_bytes())
        self.assertEqual((receipt["status"], receipt["attempts"]), ("verified", 2))

    def test_fixed_inventory_guards_every_external_rbac_object_before_apply(self):
        inventory = self.runtime.assets.SOURCE_OBJECTS
        self.assertEqual(len(inventory), 125)
        guards = self.runtime._guards(inventory)
        self.assertEqual(len(guards), 34)
        actual = {
            (row["kind"], row["namespace"], row["name"])
            for row in guards
            if row["kind"] in {"Role", "RoleBinding"}
        }
        self.assertEqual(
            actual,
            {
                ("Role", "default", "prometheus-k8s"),
                ("Role", "kube-system", "prometheus-k8s"),
                ("RoleBinding", "default", "prometheus-k8s"),
                ("RoleBinding", "kube-system", "prometheus-k8s"),
                ("RoleBinding", "kube-system", "resource-metrics-auth-reader"),
            },
        )

    def test_readiness_requires_exact_replica_node_owner_and_generated_image_evidence(self):
        snapshot = observation_fixture(self.refs)
        names = {guest.name.replace("_", ""): guest.ip for guest in self.guests}
        self.runtime.check_observation(
            snapshot, names, "cloud1runner", self.refs, self.runtime.assets.IMAGE_PINS
        )
        for mutation in (
            "image",
            "init",
            "owner",
            "node",
            "replica",
            "extra",
            "affinity",
            "controller",
        ):
            changed = deepcopy(snapshot)
            pods = [row for row in changed["objects"]["items"] if row["kind"] == "Pod"]
            if mutation == "image":
                pods[0]["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "0" * 64
            elif mutation == "init":
                pod = next(p for p in pods if p["spec"].get("initContainers"))
                pod["status"]["initContainerStatuses"][0]["state"]["terminated"]["exitCode"] = 1
            elif mutation == "owner":
                pods[0]["metadata"]["ownerReferences"][0]["uid"] = str(UUID(int=999))
            elif mutation == "node":
                pods[0]["spec"]["nodeName"] = "unassigned"
            elif mutation == "replica":
                changed["objects"]["items"][0]["status"]["readyReplicas"] = 0
            elif mutation == "affinity":
                pods[0]["spec"].pop("affinity")
            elif mutation == "controller":
                replica = deepcopy(
                    next(r for r in changed["objects"]["items"] if r["kind"] == "ReplicaSet")
                )
                replica["metadata"].update(name="extra-controller", uid=str(UUID(int=999)))
                changed["objects"]["items"].append(replica)
            else:
                changed["objects"]["items"].append(deepcopy(pods[0]))
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.runtime.check_observation(
                    changed, names, "cloud1runner", self.refs, self.runtime.assets.IMAGE_PINS
                )

    def test_pending_readiness_does_not_hide_present_wrong_image_identity(self):
        self.assertTrue(hasattr(self.runtime, "ReadinessPending"))
        snapshot = observation_fixture(self.refs)
        names = {guest.name.replace("_", ""): guest.ip for guest in self.guests}
        snapshot["objects"]["items"][0]["status"]["readyReplicas"] = 0
        with self.assertRaises(self.runtime.ReadinessPending):
            self.runtime.check_observation(
                snapshot, names, "cloud1runner", self.refs, self.runtime.assets.IMAGE_PINS
            )
        pod = next(row for row in snapshot["objects"]["items"] if row["kind"] == "Pod")
        pod["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "0" * 64
        with self.assertRaises(ValueError) as raised:
            self.runtime.check_observation(
                snapshot, names, "cloud1runner", self.refs, self.runtime.assets.IMAGE_PINS
            )
        self.assertNotIsInstance(raised.exception, self.runtime.ReadinessPending)

    def test_daemonset_pod_rewrite_rejects_broadened_or_mismatched_targets(self):
        snapshot = observation_fixture(self.refs)
        names = {guest.name.replace("_", ""): guest.ip for guest in self.guests}
        for mutation in ("template", "or", "target", "unassigned", "owner", "coverage"):
            changed = deepcopy(snapshot)
            objects = changed["objects"]["items"]
            daemon = next(row for row in objects if row["kind"] == "DaemonSet")
            pods = [
                row
                for row in objects
                if row["kind"] == "Pod"
                and row["metadata"]["ownerReferences"][0]["kind"] == "DaemonSet"
            ]
            spec = pods[0]["spec"]
            terms = spec["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"
            ]["nodeSelectorTerms"]
            if mutation == "template":
                spec["affinity"] = deepcopy(daemon["spec"]["template"]["spec"]["affinity"])
            elif mutation == "or":
                terms.append(
                    {
                        "matchFields": [
                            {"key": "metadata.name", "operator": "In", "values": ["cloud2runner"]}
                        ]
                    }
                )
            elif mutation == "target":
                terms[0]["matchFields"][0]["values"] = ["cloud2runner"]
            elif mutation == "unassigned":
                spec["nodeName"] = "unassigned"
                terms[0]["matchFields"][0]["values"] = ["unassigned"]
            elif mutation == "owner":
                pods[0]["metadata"]["ownerReferences"][0]["uid"] = str(UUID(int=999))
            else:
                pods[1]["spec"]["nodeName"] = spec["nodeName"]
                pods[1]["spec"]["affinity"] = deepcopy(spec["affinity"])
            with self.subTest(mutation=mutation), self.assertRaises(ValueError) as failure:
                self.runtime.check_observation(
                    changed, names, "cloud1runner", self.refs, self.runtime.assets.IMAGE_PINS
                )
            self.assertNotIsInstance(failure.exception, self.runtime.ReadinessPending)


if __name__ == "__main__":
    unittest.main()
