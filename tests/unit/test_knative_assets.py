"""Exercise finite Knative transforms using explicit synthetic source identities."""

from copy import deepcopy
import hashlib
import unittest
from unittest.mock import patch

import yaml

from modules.software.knative import runtime_assets as assets


def fixture():
    """Supply small synthetic documents, never acquired or qualified image pins."""
    deployments = {
        "activator": ("knative-serving", "activator"),
        "autoscaler": ("knative-serving", "autoscaler"),
        "controller": ("knative-serving", "controller"),
        "webhook": ("knative-serving", "webhook"),
        "net-kourier-controller": ("knative-serving", "controller"),
        "3scale-kourier-gateway": ("kourier-system", "kourier-gateway"),
    }
    documents = []
    for name, (namespace, container) in deployments.items():
        documents.append({
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": namespace},
            "spec": {"template": {"spec": {"containers": [{
                "name": container, "image": "example.invalid/original:tag",
                "resources": {"requests": {"cpu": "100m"}},
            }]}}},
        })
    documents.extend([
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
            "namespace": "knative-serving", "name": "config-deployment"},
         "data": {"queue-sidecar-image": "example.invalid/queue:tag"}},
        {"apiVersion": "caching.internal.knative.dev/v1alpha1", "kind": "Image",
         "metadata": {"namespace": "knative-serving", "name": "queue-proxy"},
         "spec": {"image": "example.invalid/queue:tag"}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
            "namespace": "knative-serving", "name": "config-network"}, "data": {}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {
            "namespace": "kourier-system", "name": "kourier"}, "spec": {
                "type": "LoadBalancer", "selector": {"app": "gateway"}, "ports": [
                    {"name": "http2", "port": 80, "targetPort": 8080},
                    {"name": "https", "port": 443, "targetPort": 8443}]}},
    ])
    crd = {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
           "metadata": {"name": "services.serving.knative.dev"}, "spec": {"group": "x"}}
    documents.extend([deepcopy(crd), deepcopy(crd)])
    raw = yaml.safe_dump_all(documents).encode()
    identity = lambda doc: (
        doc["apiVersion"].partition("/")[0] if "/" in doc["apiVersion"] else "",
        doc["kind"], doc["metadata"].get("namespace", ""), doc["metadata"]["name"])
    ledger = {
        "files": {"fixture.yaml": {"bytes": len(raw),
                                   "sha256": hashlib.sha256(raw).hexdigest()}},
        "objects": [list(row) for row in sorted({identity(doc) for doc in documents})],
        "duplicate_crds": [list(identity(crd))],
    }
    roles = ("activator", "autoscaler", "controller", "webhook", "queue-proxy",
             "kourier-controller", "envoy")
    pins = {role: {"source_ref": "example.invalid/" + role + "@sha256:" + str(i) * 64,
                   "config_digest": "sha256:" + "a" * 64}
            for i, role in enumerate(roles, 1)}
    refs = {role: "127.0.0.1:5000/" + role + "@" + pin["source_ref"].partition("@")[2]
            for role, pin in pins.items()}
    placement = {"controllers": ("control-a",), "workers": ("worker-a",),
                 "platform_nodes": ("control-a",)}
    return {"fixture.yaml": raw}, ledger, pins, refs, placement


class KnativeAssetsTests(unittest.TestCase):
    """Detect missing queue rewrites, broadened placement and unsafe ownership."""

    def setUp(self):
        self.files, self.ledger, self.pins, self.refs, self.placement = fixture()
        self.scope = patch.object(assets, "SOURCE", self.ledger)
        self.scope.start()
        self.addCleanup(self.scope.stop)

    def render(self):
        """Render the synthetic admitted source through the production entry point."""
        return assets.render_manifests(self.files, self.refs, self.placement, self.pins)

    def documents(self):
        """Read emitted manifests independently of the renderer's object inventory."""
        files, _inventory = self.render()
        return [yaml.safe_load(raw) for raw in files.values()]

    def test_complete_images_and_control_plane_placement(self):
        """Worker fallback and a missing queue rewrite must be observable."""
        documents = self.documents()
        deployments = [doc for doc in documents if doc["kind"] == "Deployment"]
        self.assertEqual(len(deployments), 6)
        for doc in deployments:
            pod = doc["spec"]["template"]["spec"]
            expression = pod["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"][0][
                    "matchExpressions"][0]
            self.assertEqual(expression["values"], ["control-a"])
            self.assertEqual(pod["containers"][0]["resources"]["requests"], {"cpu": "100m"})
            self.assertEqual(len(pod["tolerations"]), 2)
        queue = next(doc for doc in documents if doc["kind"] == "Image")
        config = next(doc for doc in documents if doc["metadata"]["name"] == "config-deployment")
        self.assertEqual(queue["spec"]["image"], self.refs["queue-proxy"])
        self.assertEqual(config["data"]["queue-sidecar-image"], self.refs["queue-proxy"])

    def test_fixed_http_route_and_duplicate_inventory(self):
        """Only HTTP 31080 is exposed and the duplicate CRD is emitted once."""
        files, inventory = self.render()
        self.assertEqual(len(inventory), 11)
        self.assertEqual(sum(row[1] == "CustomResourceDefinition" for row in inventory), 1)
        service = next(doc for doc in self.documents() if doc["kind"] == "Service")
        self.assertEqual(service["spec"], {"type": "NodePort", "selector": {"app": "gateway"},
                         "ports": [{"name": "http2", "port": 80, "targetPort": 8080,
                                    "nodePort": 31080}]})
        config = next(doc for doc in self.documents()
                      if doc["metadata"]["name"] == "config-network")
        self.assertEqual(config["data"]["ingress-class"], "kourier.ingress.networking.knative.dev")
        again = assets.render_manifests(dict(reversed(list(self.files.items()))), self.refs,
                                       self.placement, self.pins)
        self.assertEqual((files, inventory), again)

    def test_source_corruption_fails(self):
        """Changed source bytes cannot enter the transformation path."""
        self.files["fixture.yaml"] += b"\n"
        with self.assertRaisesRegex(ValueError, "source"):
            self.render()

    def test_preexisting_object_cannot_be_adopted(self):
        """A matching identity still requires explicit ownership rather than adoption."""
        _files, inventory = self.render()
        with self.assertRaisesRegex(ValueError, "collision"):
            assets.check_collisions(inventory, (inventory[0],))
        assets.check_collisions(inventory, (("", "Service", "other", "unrelated"),))

    def test_invalid_pins_and_unverified_reference_fail(self):
        """Reject mutable, incomplete or mismatched image reference tables."""
        for kind in ("tag", "config", "digest", "authority", "missing"):
            with self.subTest(kind=kind):
                _files, _ledger, pins, refs, _placement = fixture()
                if kind == "tag":
                    pins["envoy"]["source_ref"] = "docker.io/envoyproxy/envoy:latest"
                elif kind == "config":
                    pins["envoy"]["config_digest"] = "invalid"
                elif kind == "digest":
                    refs["envoy"] = "127.0.0.1:5000/envoy@sha256:" + "b" * 64
                elif kind == "authority":
                    refs["envoy"] = refs["envoy"].replace("5000", "5001")
                else:
                    del pins["envoy"]
                with self.assertRaises(ValueError):
                    assets.render_manifests(self.files, refs, self.placement, pins)

    def test_no_worker_or_unspecified_platform_fallback(self):
        """The complete exact control-plane set is mandatory."""
        for nodes in ((), ("worker-a",), ("control-a", "worker-a"), ("foreign",)):
            with self.subTest(nodes=nodes):
                self.placement["platform_nodes"] = nodes
                with self.assertRaises(ValueError):
                    self.render()

    def test_unexpected_duplicate_or_image_field_fails(self):
        """Changed CRDs, disguised collisions and undeclared image consumers fail."""
        for mutation in ("duplicate", "changed-crd", "init-image", "version-collision"):
            with self.subTest(mutation=mutation):
                documents = list(yaml.safe_load_all(fixture()[0]["fixture.yaml"]))
                if mutation == "duplicate":
                    documents.append(deepcopy(documents[0]))
                elif mutation == "changed-crd":
                    documents[-1]["spec"]["group"] = "changed"
                elif mutation == "version-collision":
                    documents[-1]["apiVersion"] = "apiextensions.k8s.io/v2"
                else:
                    documents[0]["spec"]["template"]["spec"]["initContainers"] = [
                        {"name": "hidden", "image": "untrusted:tag"}]
                raw = yaml.safe_dump_all(documents).encode()
                self.ledger["files"]["fixture.yaml"] = {
                    "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                with self.assertRaises(ValueError):
                    assets.render_manifests({"fixture.yaml": raw}, self.refs,
                                            self.placement, self.pins)

    def test_unrelated_policy_and_internal_service_remain_intact(self):
        """Finite transforms cannot rewrite HPA bounds, RBAC or internal routing."""
        extra = [
            {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler",
             "metadata": {"namespace": "knative-serving", "name": "activator"},
             "spec": {"minReplicas": 1, "maxReplicas": 10}},
            {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
             "metadata": {"name": "serving"}, "rules": [{"verbs": ["get"]}]},
            {"apiVersion": "v1", "kind": "Service", "metadata": {
                "namespace": "kourier-system", "name": "kourier-internal"},
             "spec": {"type": "ClusterIP", "ports": [{"port": 80, "targetPort": 8081}]}},
        ]
        raw = self.files["fixture.yaml"] + b"---\n" + yaml.safe_dump_all(extra).encode()
        self.files["fixture.yaml"] = raw
        self.ledger["files"]["fixture.yaml"] = {
            "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        self.ledger["objects"].extend([
            ["autoscaling", "HorizontalPodAutoscaler", "knative-serving", "activator"],
            ["rbac.authorization.k8s.io", "ClusterRole", "", "serving"],
            ["", "Service", "kourier-system", "kourier-internal"],
        ])
        rendered = self.documents()
        for original in extra:
            self.assertIn(original, rendered)


if __name__ == "__main__":
    unittest.main()
