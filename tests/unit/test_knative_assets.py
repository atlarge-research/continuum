"""Exercise finite Knative transforms using explicit synthetic source identities."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import io
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.request
import urllib.error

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
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
            "namespace": "knative-serving", "name": "config-features"}, "data": {}},
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
            "namespace": "knative-serving", "name": "config-domain"}, "data": {}},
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


class KnativeSourceAcquisitionTests(unittest.TestCase):
    """Fetch only hash-bound finite release files without persisting redirect credentials."""

    def test_exact_source_bytes_are_required_before_rendering(self):
        """Reject short, extended and modified bodies from the same source endpoint."""
        raw = b"small source fixture"
        ledger = {"files": {"fixture.yaml": {
            "url": "https://github.com/knative/serving/releases/download/test/fixture.yaml",
            "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
        }}}
        for body in (raw, raw[:-1], raw + b"x", b"x" * len(raw)):
            response = io.BytesIO(body)
            response.geturl = lambda: "https://release-assets.githubusercontent.com/fixture"
            with self.subTest(body=body), patch.object(assets, "SOURCE", ledger), \
                    patch("urllib.request.OpenerDirector.open", return_value=response):
                if body == raw:
                    self.assertEqual(assets.fetch_sources(), {"fixture.yaml": raw})
                else:
                    with self.assertRaises(ValueError):
                        assets.fetch_sources()

    def test_redirects_reject_downgrades_and_unrelated_origins_before_following(self):
        """A pinned body does not authorize contacting an unrelated redirect target."""
        handler = assets.ReleaseSourceRedirect()
        request = urllib.request.Request("https://github.com/knative/serving")
        for url in ("http://release-assets.githubusercontent.com/fixture",
                    "https://example.invalid/fixture", "file:///tmp/fixture",
                    "https://user:secret@release-assets.githubusercontent.com/fixture"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                handler.redirect_request(request, None, 302, "redirect", {}, url)

    def test_failed_download_does_not_disclose_signed_redirect_query(self):
        """Retain HTTP status without putting temporary artifact credentials in errors."""
        error = urllib.error.HTTPError(
            "https://release-assets.githubusercontent.com/fixture?token=private", 503,
            "unavailable", {}, None,
        )
        with patch("urllib.request.OpenerDirector.open", side_effect=error):
            with self.assertRaisesRegex(ValueError, "status=503") as raised:
                assets.fetch_sources()
        self.assertNotIn("token", str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)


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
        features, = (doc for doc in documents if doc["kind"] == "ConfigMap"
                     and doc["metadata"]["name"] == "config-features")
        self.assertEqual(features["data"]["kubernetes.podspec-affinity"], "enabled")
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
        self.assertEqual(set(queue["spec"]), {"image"})
        self.assertEqual(config["data"]["queue-sidecar-image"], self.refs["queue-proxy"])

    def test_fixed_http_route_and_duplicate_inventory(self):
        """Only HTTP 31080 is exposed and the duplicate CRD is emitted once."""
        files, inventory = self.render()
        self.assertEqual(len(inventory), 13)
        self.assertEqual(sum(row[1] == "CustomResourceDefinition" for row in inventory), 1)
        service = next(doc for doc in self.documents() if doc["kind"] == "Service")
        self.assertEqual(service["spec"], {"type": "NodePort", "selector": {"app": "gateway"},
                         "ports": [{"name": "http2", "port": 80, "targetPort": 8080,
                                    "nodePort": 31080}]})
        config = next(doc for doc in self.documents()
                      if doc["metadata"]["name"] == "config-network")
        self.assertEqual(config["data"]["ingress-class"], "kourier.ingress.networking.knative.dev")
        domain = next(doc for doc in self.documents()
                      if doc["metadata"]["name"] == "config-domain")
        self.assertEqual(domain["data"][assets.ROUTE_DOMAIN], "")
        self.assertEqual({key for key in domain["data"] if not key.startswith("_")},
                         {"continuum.test"})
        again = assets.render_manifests(dict(reversed(list(self.files.items()))), self.refs,
                                       self.placement, self.pins)
        self.assertEqual((files, inventory), again)

    def test_source_corruption_fails(self):
        """Changed source bytes cannot enter the transformation path."""
        self.files["fixture.yaml"] += b"\n"
        with self.assertRaisesRegex(ValueError, "source"):
            self.render()

    def test_missing_domain_configuration_cannot_silently_use_cluster_local_default(self):
        """A source inventory lacking the externally routable domain must fail closed."""
        documents = [doc for doc in yaml.safe_load_all(self.files["fixture.yaml"])
                     if doc["metadata"]["name"] != "config-domain"]
        raw = yaml.safe_dump_all(documents).encode()
        self.files["fixture.yaml"] = raw
        self.ledger["files"]["fixture.yaml"] = {
            "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        self.ledger["objects"] = [row for row in self.ledger["objects"]
                                  if row[-1] != "config-domain"]
        with self.assertRaisesRegex(ValueError, "transform closure"):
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


class ReviewedKnativeMetadataTests(unittest.TestCase):
    """Replay accepted metadata through offline interfaces without claiming staging."""

    def test_exact_reviewed_table_and_detached_results(self):
        """Detect changed identities and callers mutating the recipe's shared state."""
        pins = assets.reviewed_image_pins()
        encoded = (json.dumps(pins, indent=2, sort_keys=True) + "\n").encode()
        self.assertEqual(hashlib.sha256(encoded).hexdigest(),
                         "4925a6a5730a9504d36a59ebd2bcb18f7cd3980977f4c94099d7c75ab2a79eec")
        pins["envoy"]["config_digest"] = "sha256:" + "0" * 64
        self.assertNotEqual(pins, assets.reviewed_image_pins())

    def test_original_source_slots_and_historical_envoy_observation(self):
        """Keep index selectors and the historical tag interval distinct from leaves."""
        metadata = assets.SOURCE["image_metadata"]
        pins, sources = assets.reviewed_image_pins(), metadata["sources"]
        self.assertEqual(set(sources), set(assets.ROLES))
        self.assertEqual(sum(len(row["slots"]) for row in sources.values()), 8)
        self.assertEqual(len(sources["queue-proxy"]["slots"]), 2)
        for role, row in sources.items():
            self.assertEqual(row["platform"], "linux/amd64")
            self.assertEqual({key: row[key] for key in ("source_ref", "config_digest")},
                             pins[role])
            if role != "envoy":
                self.assertEqual(row["selector"].partition("@")[2], row["observed_top_digest"])
        envoy = sources["envoy"]
        self.assertEqual(envoy["selector"], "docker.io/envoyproxy/envoy:v1.37-latest")
        self.assertEqual(envoy["observed_top_digest"],
                         "sha256:7765ad61185fca9c9a770c9e2cad640d085d708ae9c22f3741345e88331472a4")
        self.assertEqual(envoy["observation_started_UTC"], "2026-11-08T02:25:26.807398+00:00")
        self.assertEqual(envoy["observation_finished_UTC"], "2026-11-08T02:25:27.238260+00:00")

    def test_stored_bad_roles_and_mutable_reference_fail(self):
        """The recorded recipe uses the existing complete immutable-pin validator."""
        for change in ("missing", "extra", "mutable"):
            source = deepcopy(assets.SOURCE)
            pins = source["image_metadata"]["pins"]
            if change == "missing":
                pins.pop("envoy")
            elif change == "extra":
                pins["unexpected"] = deepcopy(pins["envoy"])
            else:
                pins["envoy"]["source_ref"] = "docker.io/envoyproxy/envoy:v1.37-latest"
            with self.subTest(change=change), patch.object(assets, "SOURCE", source):
                with self.assertRaises(ValueError):
                    assets.reviewed_image_pins()

    def test_explicit_pins_declare_exact_configs_without_implicit_defaults(self):
        """Recorded metadata preserves finite image and controller action obligations."""
        from modules.software.knative.descriptor import DESCRIPTOR  # pylint: disable=import-outside-toplevel
        pins = assets.reviewed_image_pins()
        options = DESCRIPTOR.resolve_options({"image_pins": pins}, Path("test.yaml"), "knative")
        selection = SimpleNamespace(assigned_vm_ids=(1, 2), config=options)
        resources = (SimpleNamespace(vm_id=1, tier="cloud", tags={"role": "controller"}),
                     SimpleNamespace(vm_id=2, tier="cloud", tags={"role": "worker"}))
        declarations = assets.image_declarations(
            selection, "software.module:serving", resources, (),
        )
        self.assertEqual(len(declarations), 7)
        for image in declarations:
            self.assertEqual(image.source_ref, pins[image.role]["source_ref"])
            self.assertEqual(image.expected_config_digest, pins[image.role]["config_digest"])
            self.assertEqual(image.target_vm_ids, (1, 2) if image.role == "queue-proxy" else (1,))
        action, = DESCRIPTOR.plan_actions(selection, resources)
        self.assertEqual(action.vm_ids, (1,))
        with self.assertRaises(ValueError):
            DESCRIPTOR.resolve_options({}, Path("test.yaml"), "knative")

    def test_reviewed_leaf_references_render_both_queue_slots_deterministically(self):
        """Synthetic local references test transforms and prove no real image staging."""
        pins = assets.reviewed_image_pins()
        files, ledger, _synthetic_pins, _refs, placement = fixture()
        refs = {role: "127.0.0.1:5000/" + role + "@" + pin["source_ref"].partition("@")[2]
                for role, pin in pins.items()}
        with patch.object(assets, "SOURCE", ledger):
            rendered = assets.render_manifests(files, refs, placement, pins)
            self.assertEqual(rendered, assets.render_manifests(files, refs, placement, pins))
            documents = [yaml.safe_load(raw) for raw in rendered[0].values()]
            image_values = [image for doc in documents for image in assets._image_fields(doc)]  # pylint: disable=protected-access
            self.assertEqual(len(image_values), 8)
            self.assertEqual(image_values.count(refs["queue-proxy"]), 2)
            self.assertEqual(set(image_values), set(refs.values()))
            refs["envoy"] = "127.0.0.1:5000/envoy@sha256:" + "0" * 64
            with self.assertRaises(ValueError):
                assets.render_manifests(files, refs, placement, pins)


if __name__ == "__main__":
    unittest.main()
