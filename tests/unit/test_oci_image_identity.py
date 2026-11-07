"""Offline OCI identity and declaration fixtures."""

import hashlib
import json
import unittest

from infrastructure import oci_image_identity as oci
from input.configuration import image_requirements as requirements


DIGEST = "sha256:" + "a" * 64
SOURCE = "registry.example:5000/project/proof@" + DIGEST


def _digest(blob):
    return "sha256:" + hashlib.sha256(blob).hexdigest()


CONFIG = json.dumps({
    "os": "linux",
    "architecture": "amd64",
    "rootfs": {"type": "layers", "diff_ids": [_digest(b"diff one"), _digest(b"diff two")]},
}).encode()


def _descriptor(media_type, blob):
    return {"mediaType": media_type, "size": len(blob), "digest": _digest(blob)}


def _manifest(config=CONFIG, layers=(b"one", b"two")):
    return {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": _descriptor("application/vnd.oci.image.config.v1+json", config),
        "layers": [
            _descriptor("application/vnd.oci.image.layer.v1.tar+gzip", layer)
            for layer in layers
        ],
    }


def _verify(manifest, config=CONFIG, **options):
    blob = manifest if isinstance(manifest, bytes) else json.dumps(manifest).encode()
    return oci.verify_leaf(blob, config, _digest(blob), "linux/amd64", **options)


class OciLeafIdentityTests(unittest.TestCase):
    """Verify authenticated identities from representative raw manifest and config bytes."""

    def test_authenticates_exact_bytes_and_returns_ordered_descriptors(self):
        """Whitespace changes affect the digest and layer order remains significant."""
        blob = json.dumps(_manifest(), indent=2).encode()
        identity = oci.verify_leaf(blob, CONFIG, _digest(blob), "linux/amd64")
        self.assertEqual(identity.manifest_digest, _digest(blob))
        self.assertEqual(identity.config_digest, _digest(CONFIG))
        self.assertEqual(identity.platform, "linux/amd64")
        self.assertEqual(tuple(layer.digest for layer in identity.layers),
                         (_digest(b"one"), _digest(b"two")))
        with self.assertRaisesRegex(ValueError, "manifest digest"):
            oci.verify_leaf(blob + b"\n", CONFIG, _digest(blob), "linux/amd64")

    def test_checks_config_size_and_digest_and_expected_config(self):
        """The config must match both its descriptor and any trusted independent pin."""
        manifest = _manifest()
        manifest["config"]["size"] += 1
        with self.assertRaisesRegex(ValueError, "config size"):
            _verify(manifest)
        with self.assertRaisesRegex(ValueError, "config digest"):
            _verify(_manifest(), CONFIG.replace(b"amd64", b"arm64"))
        with self.assertRaisesRegex(ValueError, "expected config"):
            _verify(_manifest(), expected_config_digest=DIGEST)

    def test_authenticates_platform_from_config(self):
        """Architecture, OS and variant each have to match the selected guest."""
        for config in (CONFIG.replace(b"amd64", b"arm64"), CONFIG.replace(b"linux", b"other"),
                       CONFIG[:-1] + b',"variant":"v8"}'):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, "platform"):
                _verify(_manifest(config), config)
        config = CONFIG.replace(b"amd64", b"arm64/v8")
        manifest = json.dumps(_manifest(config)).encode()
        with self.assertRaisesRegex(ValueError, "platform"):
            oci.verify_leaf(manifest, config, _digest(manifest), "linux/arm64/v8")

    def test_rejects_duplicate_keys_malformed_json_and_index(self):
        """Ambiguous JSON and multi-platform indexes cannot stand in for a runnable leaf."""
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            _verify(b'{"schemaVersion":1,"schemaVersion":2}')
        duplicate_config = b'{"os":"other","os":"linux","architecture":"amd64"}'
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            _verify(_manifest(duplicate_config), duplicate_config)
        for blob in (b"{}", b'{"bad":NaN}', b"\xff", b"{"):
            with self.subTest(blob=blob), self.assertRaises(ValueError):
                _verify(blob)
        manifest = _manifest()
        manifest["mediaType"] = "application/vnd.oci.image.index.v1+json"
        with self.assertRaisesRegex(ValueError, "runnable"):
            _verify(manifest)

    def test_validates_every_layer_descriptor(self):
        """An invalid descriptor anywhere in the ordered layer list fails verification."""
        for key, value in (("mediaType", "text/plain"), ("size", -1),
                           ("size", True), ("digest", "sha256:short")):
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, "layer"):
                manifest = _manifest()
                manifest["layers"][1][key] = value
                _verify(manifest)

    def test_requires_runnable_rootfs_matching_the_manifest_layer_count(self):
        """Authenticate a valid rootfs, allowing a scratch image with zero layers."""
        invalid_roots = (
            None, {}, {"type": "other", "diff_ids": [DIGEST, DIGEST]},
            {"type": "layers", "diff_ids": "not a list"},
            {"type": "layers", "diff_ids": [DIGEST]},
            {"type": "layers", "diff_ids": [DIGEST, DIGEST, DIGEST]},
            {"type": "layers", "diff_ids": [DIGEST, DIGEST.upper()]},
        )
        for rootfs in invalid_roots:
            with self.subTest(rootfs=rootfs), self.assertRaisesRegex(ValueError, "rootfs"):
                config = json.dumps(dict(json.loads(CONFIG), rootfs=rootfs)).encode()
                _verify(_manifest(config), config)

        scratch = json.dumps(dict(json.loads(CONFIG), rootfs={
            "type": "layers", "diff_ids": [],
        })).encode()
        self.assertEqual(_verify(_manifest(scratch, layers=()), scratch).layers, ())


class ImageDeclarationTests(unittest.TestCase):
    """Check the declaration and immutable lookup contract used by benchmark modules."""

    def declaration(self, **overrides):
        """Build a valid declaration with selected fields replaced."""
        return requirements.ImageDeclaration(**{
            "owner": "benchmark.stage:proof", "role": "worker", "source_ref": SOURCE,
            "local_name": "proof/worker", "target_vm_ids": (2, 1), "platform": "linux/amd64",
            **overrides,
        })

    def test_pinned_source_rejects_loopback_and_ambiguous_numeric_authorities(self):
        """Registry authorities must not route an external source through loopback."""
        for host in (
            "localhost", "foo.localhost", "localhost:5000", "127.0.0.2", "127.1", "0.0.0.0",
            "0177.0.0.1", "0x7f.0.0.1", "2130706433:5000", "0x7f000001:5000",
        ):
            with self.subTest(host=host), self.assertRaises(ValueError):
                self.declaration(source_ref=f"{host}/project/proof@{DIGEST}")

    def test_pinned_source_resolves_explicit_and_implicit_registry_authorities(self):
        """Preserve Docker Hub shorthand and accept canonical external authorities."""
        for source, authority in (
            ("busybox", "docker.io"), ("owner/proof", "docker.io"),
            ("docker.io/library/busybox", "docker.io"),
            ("registry.example:5000/project/proof", "registry.example:5000"),
            ("192.0.2.1:5000/project/proof", "192.0.2.1:5000"),
        ):
            with self.subTest(source=source):
                ref = f"{source}@{DIGEST}"
                self.assertEqual(requirements.external_tls_authority(ref), authority)
                self.assertEqual(self.declaration(source_ref=ref).source_ref, ref)

    def test_validates_explicit_refs_and_local_aliases(self):
        """Reject ambiguous, malformed and out-of-scope reference syntax."""
        for source in ("https://" + SOURCE, SOURCE[:-1], SOURCE.replace("@", ":tag@"),
                       SOURCE.replace("5000", "99999"), SOURCE.replace("/proof", "/../proof"),
                       SOURCE.replace("/proof", "/proof%2fpart"),
                       SOURCE.replace("/proof", "/Proof"),
                       SOURCE.replace("/proof", "/proof;echo"), SOURCE + " "):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.declaration(source_ref=source)
        for alias in ("../proof", "proof@" + DIGEST, "registry.example/proof",
                      "remote:5000/proof", "proof:tag\n", "/proof"):
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                self.declaration(local_name=alias)
        self.assertEqual(self.declaration().target_vm_ids, (1, 2))
        self.assertEqual(self.declaration().source_digest, DIGEST)
        mutable = self.declaration(source_ref="owner/proof:tag", platform=None)
        self.assertIsNone(mutable.source_digest)
        with self.assertRaises(ValueError):
            self.declaration(source_ref="owner/proof:tag", platform={})
        with self.assertRaises(ValueError):
            self.declaration(platform=None)
        with self.assertRaises(ValueError):
            self.declaration(expected_config_digest="sha256:short")

    def test_orders_declarations_and_rejects_conflicting_aliases_or_roles(self):
        """Deterministic bindings may share an alias only for the same image identity."""
        worker = self.declaration()
        endpoint = self.declaration(role="endpoint")
        self.assertEqual(requirements.validate_image_declarations([worker, endpoint]),
                         (endpoint, worker))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            requirements.validate_image_declarations([worker, worker])
        conflicting = self.declaration(role="endpoint", local_name="proof/worker:latest",
                                       source_ref=SOURCE.replace(DIGEST, _digest(b"other")))
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            requirements.validate_image_declarations([worker, conflicting])

    def test_pinned_lookup_requires_exact_owner_role_registry_repo_and_digest(self):
        """Resolve the scoped immutable ref and reject stale or missing observations."""
        worker = self.declaration()
        verified = "local:5000/proof/worker@" + DIGEST
        mapping = {worker.local_name: verified}
        resolve = requirements.verified_image_ref
        self.assertEqual(resolve([worker], mapping, "local:5000", worker.owner, worker.role),
                         verified)
        with self.assertRaisesRegex(ValueError, "No image"):
            resolve([worker], mapping, "local:5000", worker.owner, "endpoint")
        with self.assertRaisesRegex(ValueError, "verified"):
            resolve([worker], None, "local:5000", worker.owner, worker.role)
        implicit_hub_ref = "registry/proof/worker@" + DIGEST
        with self.assertRaisesRegex(ValueError, "registry authority"):
            resolve([worker], {worker.local_name: implicit_hub_ref}, "registry",
                    worker.owner, worker.role)
        for registry in ("localhost", "registry.example"):
            scoped_ref = f"{registry}/proof/worker@{DIGEST}"
            self.assertEqual(
                resolve([worker], {worker.local_name: scoped_ref}, registry,
                        worker.owner, worker.role),
                scoped_ref,
            )
        for candidate in (None, verified.replace("local:", "other:"),
                          verified.replace("/worker", "/other"),
                          verified.replace(DIGEST, _digest(b"other")),
                          "local:5000/proof/worker:latest"):
            with self.subTest(candidate=candidate), self.assertRaisesRegex(ValueError, "verified"):
                resolve([worker], {worker.local_name: candidate}, "local:5000",
                        worker.owner, worker.role)
