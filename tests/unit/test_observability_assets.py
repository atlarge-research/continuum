"""Offline source admission and finite monitoring-manifest transformations."""

import copy
import hashlib
import importlib
import importlib.util
import io
import tarfile
import unittest
from unittest import mock

import yaml


def source_fixture():
    """Small independent manifests exercise all admitted image-bearing workload shapes."""
    rows = (
        ("grafana-deployment.yaml", "Deployment", "grafana", {"grafana": "grafana"}),
        (
            "blackboxExporter-deployment.yaml",
            "Deployment",
            "blackbox-exporter",
            {
                "blackbox-exporter": "blackbox-exporter",
                "module-configmap-reloader": "configmap-reload",
                "kube-rbac-proxy": "kube-rbac-proxy",
            },
        ),
        (
            "kubeStateMetrics-deployment.yaml",
            "Deployment",
            "kube-state-metrics",
            {
                "kube-state-metrics": "kube-state-metrics",
                "kube-rbac-proxy-main": "kube-rbac-proxy",
                "kube-rbac-proxy-self": "kube-rbac-proxy",
            },
        ),
        (
            "nodeExporter-daemonset.yaml",
            "DaemonSet",
            "node-exporter",
            {"node-exporter": "node-exporter", "kube-rbac-proxy": "kube-rbac-proxy"},
        ),
        (
            "prometheusOperator-deployment.yaml",
            "Deployment",
            "prometheus-operator",
            {"prometheus-operator": "prometheus-operator", "kube-rbac-proxy": "kube-rbac-proxy"},
        ),
        (
            "prometheusAdapter-deployment.yaml",
            "Deployment",
            "prometheus-adapter",
            {"prometheus-adapter": "prometheus-adapter"},
        ),
    )
    # Explicit tags are independent of production's source-pin table.
    tags = {
        "grafana": "grafana/grafana:9.5.3",
        "blackbox-exporter": "quay.io/prometheus/blackbox-exporter:v0.24.0",
        "configmap-reload": "jimmidyson/configmap-reload:v0.5.0",
        "kube-rbac-proxy": "quay.io/brancz/kube-rbac-proxy:v0.14.2",
        "kube-state-metrics": "registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.9.2",
        "node-exporter": "quay.io/prometheus/node-exporter:v1.6.1",
        "prometheus-operator": "quay.io/prometheus-operator/prometheus-operator:v0.67.1",
        "prometheus-adapter": "registry.k8s.io/prometheus-adapter/prometheus-adapter:v0.11.1",
        "prometheus": "quay.io/prometheus/prometheus:v2.46.0",
        "alertmanager": "quay.io/prometheus/alertmanager:v0.26.0",
        "prometheus-config-reloader": "quay.io/prometheus-operator/prometheus-config-reloader:v0.67.1",
    }
    files = {
        "LICENSE": b"fixture license\n",
        "manifests/setup/namespace.yaml": b"apiVersion: v1\nkind: Namespace\nmetadata: {name: monitoring}\n",
    }
    for file, kind, name, containers in rows:
        pod = {
            "nodeSelector": {"kubernetes.io/os": "linux"},
            "containers": [
                {"name": container, "image": tags[role]} for container, role in containers.items()
            ],
        }
        if name == "prometheus-operator":
            pod["containers"][0]["args"] = [
                "--prometheus-config-reloader=" + tags["prometheus-config-reloader"]
            ]
        files["manifests/" + file] = yaml.safe_dump(
            {
                "apiVersion": "apps/v1",
                "kind": kind,
                "metadata": {"name": name, "namespace": "monitoring"},
                "spec": {"template": {"spec": pod}},
            }
        ).encode()
    for file, kind, name, role, replicas in (
        ("prometheus-prometheus.yaml", "Prometheus", "k8s", "prometheus", 2),
        ("alertmanager-alertmanager.yaml", "Alertmanager", "main", "alertmanager", 3),
    ):
        files["manifests/" + file] = yaml.safe_dump(
            {
                "apiVersion": "monitoring.coreos.com/v1",
                "kind": kind,
                "metadata": {"name": name, "namespace": "monitoring"},
                "spec": {
                    "image": tags[role],
                    "replicas": replicas,
                    "nodeSelector": {"kubernetes.io/os": "linux"},
                },
            }
        ).encode()
    return files, tags


def archive_fixture(files, *, special=None):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo("kube-prometheus-fixture/" + name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        if special is not None:
            archive.addfile(special)
    return out.getvalue()


class ObservabilityAssetsTests(unittest.TestCase):
    def setUp(self):
        name = "modules.software.observability.runtime_assets"
        self.assertIsNotNone(importlib.util.find_spec(name), "module-owned assets are missing")
        self.assets = importlib.import_module(name)
        self.files, self.tags = source_fixture()
        self.refs = {
            role: "127.0.0.1:5000/observability-" + role + "@sha256:" + "a" * 64
            for role in self.tags
        }

    def admitted(self, files=None):
        files = self.files if files is None else files
        return mock.patch.object(
            self.assets,
            "SOURCE_FILES",
            {
                name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                for name, data in files.items()
            },
        )

    def test_render_preserves_setup_and_changes_only_images_argument_and_affinity(self):
        before = copy.deepcopy(self.files)
        with self.admitted():
            actual = self.assets.render_manifests(
                self.files, self.refs, ("control", "worker"), ("worker",)
            )
        self.assertEqual(self.files, before)
        self.assertEqual(
            actual["manifests/setup/namespace.yaml"], before["manifests/setup/namespace.yaml"]
        )
        for name in actual:
            if "/setup/" in name or name == "LICENSE":
                continue
            document = yaml.safe_load(actual[name])
            pod = (
                document["spec"]
                if document["kind"] in {"Prometheus", "Alertmanager"}
                else (document["spec"]["template"]["spec"])
            )
            affinity = pod["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"
            ]["nodeSelectorTerms"]
            self.assertEqual(
                affinity[0]["matchExpressions"][0]["values"],
                ["control", "worker"] if document["kind"] == "DaemonSet" else ["worker"],
            )
            self.assertEqual(pod["nodeSelector"], {"kubernetes.io/os": "linux"})
        operator = yaml.safe_load(actual["manifests/prometheusOperator-deployment.yaml"])
        self.assertEqual(
            operator["spec"]["template"]["spec"]["containers"][0]["args"],
            ["--prometheus-config-reloader=" + self.refs["prometheus-config-reloader"]],
        )

    def test_source_mutation_and_unexpected_operand_cannot_render(self):
        with self.admitted():
            changed = dict(self.files)
            changed["manifests/prometheus-prometheus.yaml"] += b"# modified\n"
            with self.assertRaisesRegex(ValueError, "source"):
                self.assets.render_manifests(changed, self.refs, ("c", "w"), ("w",))

        changed = dict(self.files)
        name = "manifests/prometheus-prometheus.yaml"
        document = yaml.safe_load(changed[name])
        document["spec"]["thanos"] = {"image": "example/unplanned:tag"}
        changed[name] = yaml.safe_dump(document).encode()
        with self.admitted(changed), self.assertRaisesRegex(ValueError, "image|operand"):
            self.assets.render_manifests(changed, self.refs, ("c", "w"), ("w",))

    def test_renderer_cannot_place_workers_outside_the_declared_node_envelope(self):
        with self.admitted():
            for workers in (("unassigned",), ("control", "worker")):
                with self.subTest(workers=workers), self.assertRaises(ValueError):
                    self.assets.render_manifests(
                        self.files, self.refs, ("control", "worker"), workers
                    )

    def test_archive_admission_rejects_special_duplicate_missing_and_bad_source(self):
        with self.admitted(), mock.patch.object(
            self.assets, "ARCHIVE_ROOT", "kube-prometheus-fixture"
        ):
            self.assertEqual(self.assets.read_archive(archive_fixture(self.files)), self.files)
            special = tarfile.TarInfo("kube-prometheus-fixture/escape")
            special.type, special.linkname = tarfile.SYMTYPE, "/tmp/escape"
            with self.assertRaises(ValueError):
                self.assets.read_archive(archive_fixture(self.files, special=special))
            special = tarfile.TarInfo("kube-prometheus-fixture/LICENSE")
            with self.assertRaises(ValueError):
                self.assets.read_archive(archive_fixture(self.files, special=special))
            with self.assertRaises(ValueError):
                self.assets.read_archive(archive_fixture({"LICENSE": b"wrong"}))

    def test_known_lists_flatten_and_unknown_or_duplicate_shapes_fail(self):
        document = {
            "kind": "RoleBindingList",
            "apiVersion": "v1",
            "items": [
                {
                    "apiVersion": "rbac.authorization.k8s.io/v1",
                    "kind": "RoleBinding",
                    "metadata": {"name": "prometheus-k8s", "namespace": "default"},
                },
            ],
        }
        files = {"manifests/list.yaml": yaml.safe_dump(document).encode()}
        actual = self.assets.manifest_inventory(files)
        self.assertEqual(actual[0]["namespace"], "default")
        self.assertEqual(actual[0]["name"], "prometheus-k8s")
        for malformed in (
            {**document, "kind": "UnrecognizedList"},
            {**document, "items": document["items"] * 2},
            {**document, "items": [{"kind": "Service", "metadata": {"name": "other"}}]},
        ):
            with self.assertRaises(ValueError):
                self.assets.manifest_inventory(
                    {"manifests/list.yaml": yaml.safe_dump(malformed).encode()}
                )

    def test_fixed_download_rejects_size_digest_and_redirect_changes(self):
        raw = b"source bytes"
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = self.assets.ARCHIVE_URL
        response.read.return_value = raw
        opener = mock.Mock()
        opener.open.return_value = response
        with mock.patch.object(self.assets.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(ValueError, "archive"):
                self.assets.fetch_source()
            with (
                mock.patch.object(self.assets, "ARCHIVE_SIZE", len(raw)),
                mock.patch.object(self.assets, "ARCHIVE_SHA256", hashlib.sha256(raw).hexdigest()),
            ):
                self.assertEqual(self.assets.fetch_source(), raw)
                response.geturl.return_value = "http://different.invalid/source"
                with self.assertRaises(ValueError):
                    self.assets.fetch_source()
        with self.assertRaises(ValueError):
            self.assets._SameOrigin().redirect_request(
                None, None, 302, "redirect", {}, "http://different.invalid/archive"
            )


if __name__ == "__main__":
    unittest.main()
