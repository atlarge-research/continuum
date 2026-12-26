"""Offline OCI identity and declaration fixtures."""

import hashlib
import json
import unittest
from copy import deepcopy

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


def _leaf(manifest):
    """Supply the correct digest even when testing a malformed response body."""
    blob = manifest if isinstance(manifest, bytes) else json.dumps(manifest).encode()
    return oci.verify_leaf_manifest(blob, _digest(blob))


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

    def test_recovered_wasi_docker_leaf_preserves_exact_metadata_identity(self):
        """Raw metadata only: no layer payload, registry, guest pull or engine execution."""
        leaf = "sha256:84bad8b4bd4b606fa9b959e94ab0ecdb6fee17d9d6eba5fc5ff218feb5c05ba0"
        config = "sha256:ef235c23bc9fc557460d61da28ceaa014c6cc81a0f24683d418a270c59436398"
        identity = oci.verify_leaf(
            WASI_MANIFEST, WASI_CONFIG, leaf, "wasi/wasm", expected_config_digest=config
        )
        self.assertEqual(
            (identity.manifest_digest, identity.config_digest, identity.platform),
            (leaf, config, "wasi/wasm"),
        )
        self.assertEqual(identity.manifest.config.size, 654)
        self.assertEqual(
            identity.layers,
            (
                oci.BlobDescriptor(
                    "sha256:4368b956f626e22367c8d7680324ff0e53aa5dff0d618f842c15f9a4acbb6ff9",
                    462217,
                    "application/vnd.docker.image.rootfs.diff.tar.gzip",
                ),
            ),
        )
        # Existing OCI media decoding also accepts WASI; no Docker-only bypass.
        minimal = json.dumps(
            {
                "os": "wasi",
                "architecture": "wasm",
                "rootfs": {
                    "type": "layers",
                    "diff_ids": [_digest(b"one"), _digest(b"two")],
                },
            }
        ).encode()
        raw = json.dumps(_manifest(minimal)).encode()
        self.assertEqual(oci.verify_leaf(raw, minimal, _digest(raw), "wasi/wasm").platform, "wasi/wasm")

    def test_wasi_reuses_platform_config_and_rootfs_fail_closed_checks(self):
        """Neither platform admission nor a known leaf bypasses authenticated metadata."""
        for manifest, config, platform in (
            (WASI_MANIFEST, WASI_CONFIG, "linux/amd64"),
            (json.dumps(_manifest()).encode(), CONFIG, "wasi/wasm"),
        ):
            with self.subTest(platform=platform), self.assertRaisesRegex(ValueError, "platform"):
                oci.verify_leaf(manifest, config, _digest(manifest), platform)
        original = json.loads(WASI_CONFIG)
        invalid = [
            dict(original, os="linux"),
            dict(original, architecture="wasm32"),
            dict(original, variant="v1"),
            dict(original, rootfs={"type": "other"}),
            dict(original, rootfs={"type": "layers", "diff_ids": []}),
            dict(original, rootfs={"type": "layers", "diff_ids": ["sha256:bad"]}),
        ]
        for value in invalid:
            config = json.dumps(value).encode()
            manifest = json.loads(WASI_MANIFEST)
            manifest["config"] = _descriptor(manifest["config"]["mediaType"], config)
            raw = json.dumps(manifest).encode()
            with self.subTest(value=value), self.assertRaises(ValueError):
                oci.verify_leaf(raw, config, _digest(raw), "wasi/wasm")
        for mutate in ("index", "schema", "media", "size", "pin", "bytes", "duplicate"):
            manifest = deepcopy(json.loads(WASI_MANIFEST))
            config, options = WASI_CONFIG, {}
            if mutate == "index":
                manifest["mediaType"] = "application/vnd.oci.image.index.v1+json"
            elif mutate == "schema":
                manifest["schemaVersion"] = 1
            elif mutate == "media":
                manifest["layers"][0]["mediaType"] = "application/octet-stream"
            elif mutate == "size":
                manifest["config"]["size"] += 1
            elif mutate == "pin":
                options["expected_config_digest"] = DIGEST
            elif mutate == "bytes":
                config += b" "
            else:
                config = WASI_CONFIG[:-1] + b',"os":"wasi"}'
                manifest["config"] = _descriptor(manifest["config"]["mediaType"], config)
            raw = json.dumps(manifest).encode()
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                oci.verify_leaf(raw, config, _digest(raw), "wasi/wasm", **options)

    def test_recovered_python_index_and_unknown_attestation_are_not_runnable_leaves(self):
        """A caller still needs the executable leaf; no index selection is introduced."""
        self.assertEqual(
            _digest(PYTHON_INDEX),
            "sha256:38bd861baac8dbe3404a3b523fd733059d4b6be9579f9cf116e9c5e51feb3fbb",
        )
        index = json.loads(PYTHON_INDEX)
        self.assertEqual(
            {
                tuple(row["platform"][key] for key in ("os", "architecture"))
                for row in index["manifests"]
            },
            {("linux", "amd64"), ("unknown", "unknown")},
        )
        with self.assertRaisesRegex(ValueError, "runnable"):
            oci.verify_leaf_manifest(PYTHON_INDEX, _digest(PYTHON_INDEX))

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

    def test_requires_exactly_one_complete_manifest(self):
        """A matching digest cannot rescue trailing JSON or incomplete schema-2 fields."""
        raw = json.dumps(_manifest()).encode()
        self.assertEqual(_leaf(raw + b"\n \t\n").config.digest, _digest(CONFIG))
        for tail in (b"\ninvalid", b'\n{"extra": true}'):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                _leaf(raw + tail)
        for key, values in (("schemaVersion", (2.0, "2")), ("config", ([],)),
                            ("layers", ({}, [None]))):
            for value in (None, *values):
                manifest = _manifest()
                if value is None:
                    del manifest[key]
                else:
                    manifest[key] = value
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    _leaf(manifest)

    def test_descriptor_types_follow_the_manifest_family(self):
        """Accept all supported OCI and Docker layer encodings in descriptor order."""
        docker_config = "application/vnd.docker.container.image.v1+json"
        docker_layers = ("application/vnd.docker.image.rootfs.diff.tar.gzip",
                         "application/vnd.docker.image.rootfs.foreign.diff.tar.gzip")
        oci_layers = tuple(f"application/vnd.oci.image.layer{kind}.v1.tar{compression}"
                           for kind in ("", ".nondistributable")
                           for compression in ("", "+gzip", "+zstd"))
        for family, config, layers in (
            (oci.OCI_MANIFEST, "application/vnd.oci.image.config.v1+json", oci_layers),
            (oci.DOCKER_MANIFEST, docker_config, docker_layers),
        ):
            manifest = _manifest()
            manifest["mediaType"] = family
            manifest["config"]["mediaType"] = config
            manifest["layers"] = [_descriptor(kind, b"layer") for kind in layers]
            self.assertEqual(tuple(item.media_type for item in _leaf(manifest).layers), layers)

    def test_validates_config_and_each_layer_descriptor(self):
        """Check malformed values and Docker substitutions within an OCI manifest."""
        for part, wrong_family in (
            ("config", "application/vnd.docker.container.image.v1+json"),
            ("layer", "application/vnd.docker.image.rootfs.diff.tar.gzip"),
        ):
            for key, value in (("mediaType", wrong_family), ("mediaType", "text/plain"),
                               ("size", -1), ("size", True), ("digest", "sha256:short")):
                manifest = _manifest()
                target = manifest["config"] if part == "config" else manifest["layers"][1]
                target[key] = value
                with self.subTest(part=part, key=key, value=value), self.assertRaisesRegex(
                    ValueError, part
                ):
                    _leaf(manifest)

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

    def test_image_platforms_do_not_imply_guest_execution_platforms(self):
        """Keep exact image platform admission, including preexisting ARM declarations."""
        self.assertEqual(
            requirements.REGISTRY_GUEST_IMAGE_PLATFORMS, frozenset({"linux/amd64", "wasi/wasm"})
        )
        for platform in ("linux/amd64", "linux/arm64", "linux/arm64/v8", "wasi/wasm"):
            self.assertTrue(requirements.is_supported_image_platform(platform))
            self.assertEqual(self.declaration(platform=platform).platform, platform)
        for platform in (
            None,
            {},
            1,
            "WASI/wasm",
            "wasi/wasm/v1",
            "wasi/wasm32",
            "linux/wasm",
            "wasi/amd64",
            "unknown/unknown",
        ):
            with self.subTest(platform=platform):
                self.assertFalse(requirements.is_supported_image_platform(platform))
                with self.assertRaises(ValueError):
                    self.declaration(platform=platform)

    def test_alias_identity_includes_platform_source_and_config_for_wasi(self):
        """Sharing an exact artifact never permits a different platform or config pin."""
        worker = self.declaration(platform="wasi/wasm", expected_config_digest=DIGEST)
        other = self.declaration(role="other", platform="wasi/wasm", expected_config_digest=DIGEST)
        self.assertEqual(len(requirements.validate_image_declarations((worker, other))), 2)
        verified = "local:5000/proof/worker@" + DIGEST
        self.assertEqual(
            requirements.verified_image_ref(
                (worker, other),
                {worker.local_name: verified},
                "local:5000",
                worker.owner,
                worker.role,
            ),
            verified,
        )
        for change in (
            {"platform": "linux/amd64"},
            {"expected_config_digest": _digest(b"other")},
            {"source_ref": SOURCE.replace(DIGEST, _digest(b"other"))},
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "Conflicting"):
                requirements.validate_image_declarations(
                    (
                        worker,
                        self.declaration(
                            **{
                                "role": "other",
                                "platform": "wasi/wasm",
                                "expected_config_digest": DIGEST,
                                **change,
                            }
                        ),
                    )
                )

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

    def test_mapped_lookup_preserves_exact_repository_and_source_digest(self):
        worker = self.declaration()
        mapped = "continuum/test/workloads/proof/worker:sha256-run"
        reference = "local:5000/" + mapped.partition(":")[0] + "@" + DIGEST
        resolve = requirements.verified_image_ref
        self.assertEqual(resolve([worker], {worker.local_name: reference}, "local:5000",
                                 worker.owner, worker.role, mapped_repository=mapped), reference)
        for candidate in (reference.replace("continuum/test", "continuum/other"),
                          reference.replace(DIGEST, _digest(b"different")),
                          "local:5000/proof/worker@" + DIGEST):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                resolve([worker], {worker.local_name: candidate}, "local:5000",
                        worker.owner, worker.role, mapped_repository=mapped)
        for invalid in ("../proof/worker", "other:5000/proof/worker", "proof//worker"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                resolve([worker], {worker.local_name: reference}, "local:5000",
                        worker.owner, worker.role, mapped_repository=invalid)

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


WASI_MANIFEST = (
    b'{\n  "schemaVersion": 2,\n  "mediaType": "applicat'
    b'ion/vnd.docker.distribution.manifest.v2+json",\n '
    b' "config": {\n    "mediaType": "application/vnd.d'
    b'ocker.container.image.v1+json",\n    "digest": "s'
    b'ha256:ef235c23bc9fc557460d61da28ceaa014c6cc81a0f'
    b'24683d418a270c59436398",\n    "size": 654\n  },\n  '
    b'"layers": [\n    {\n      "mediaType": "applicatio'
    b'n/vnd.docker.image.rootfs.diff.tar.gzip",\n      '
    b'"digest": "sha256:4368b956f626e22367c8d7680324ff'
    b'0e53aa5dff0d618f842c15f9a4acbb6ff9",\n      "size'
    b'": 462217\n    }\n  ]\n}'
)


WASI_CONFIG = (
    b'{"architecture":"wasm","config":{"Env":["PATH=/u'
    b'sr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:'
    b'/sbin:/bin"],"Entrypoint":["/main.wasm"],"Workin'
    b'gDir":"/","OnBuild":null},"created":"2024-04-30T'
    b'00:20:38.047652959Z","history":[{"created":"2024'
    b'-04-30T00:20:38.047652959Z","created_by":"COPY t'
    b'arget/wasm32-wasi/debug/untitled.wasm /main.wasm'
    b' # buildkit","comment":"buildkit.dockerfile.v0"}'
    b',{"created":"2024-04-30T00:20:38.047652959Z","cr'
    b'eated_by":"ENTRYPOINT [\\"/main.wasm\\"]","comment'
    b'":"buildkit.dockerfile.v0","empty_layer":true}],'
    b'"os":"wasi","rootfs":{"type":"layers","diff_ids"'
    b':["sha256:4aaa4fdf9549dcfc2c59113efc43e65dc634a8'
    b'11cf49dbbb4cf9a1c51254a177"]}}'
)


PYTHON_INDEX = (
    b'{\n  "mediaType": "application/vnd.oci.image.inde'
    b'x.v1+json",\n  "schemaVersion": 2,\n  "manifests":'
    b' [\n    {\n      "mediaType": "application/vnd.oci'
    b'.image.manifest.v1+json",\n      "digest": "sha25'
    b'6:fd610b24a34f7d30d573840fb513f320215ca57d4e75d5'
    b'2bc5abb537a7ef570f",\n      "size": 1622,\n      "'
    b'platform": {\n        "architecture": "amd64",\n  '
    b'      "os": "linux"\n      }\n    },\n    {\n      "'
    b'mediaType": "application/vnd.oci.image.manifest.'
    b'v1+json",\n      "digest": "sha256:669d65d3903d43'
    b'4d68d5a15de7b6a973ccfe5289594ec13987ff9edc847e1f'
    b'd9",\n      "size": 566,\n      "annotations": {\n '
    b'       "vnd.docker.reference.digest": "sha256:fd'
    b'610b24a34f7d30d573840fb513f320215ca57d4e75d52bc5'
    b'abb537a7ef570f",\n        "vnd.docker.reference.t'
    b'ype": "attestation-manifest"\n      },\n      "pla'
    b'tform": {\n        "architecture": "unknown",\n   '
    b'     "os": "unknown"\n      }\n    }\n  ]\n}'
)
