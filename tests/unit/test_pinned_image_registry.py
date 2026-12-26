"""Offline tests for pinned registry staging."""

import hashlib
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from infrastructure import pinned_image_registry as registry
from input.configuration.image_requirements import ImageDeclaration
from tests.unit.test_oci_image_identity import WASI_CONFIG, WASI_MANIFEST
from modules.benchmarks.text_translation.fixture import PINS as TRANSLATION_PINS


def _sha(blob):
    return "sha256:" + hashlib.sha256(blob).hexdigest()


LAYER = b"one compressed layer"
CONFIG = json.dumps({
    "os": "linux", "architecture": "amd64",
    "rootfs": {"type": "layers", "diff_ids": [_sha(b"uncompressed layer")]},
}).encode()
MANIFEST = json.dumps({
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.manifest.v1+json",
    "config": {
        "mediaType": "application/vnd.oci.image.config.v1+json",
        "size": len(CONFIG), "digest": _sha(CONFIG),
    },
    "layers": [{
        "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
        "size": len(LAYER), "digest": _sha(LAYER),
    }],
}, indent=2).encode()
PIN = _sha(MANIFEST)
SOURCE = f"docker.io/library/proof@{PIN}"


def _declaration(role="worker", alias="proof:stable", config_digest=None):
    return ImageDeclaration(
        "benchmark.stage:proof", role, SOURCE, alias, (1,), "linux/amd64", config_digest,
    )


def _binding(loopback="127.0.0.1:5000", guest="192.0.2.1:5000"):
    return registry.OwnedRegistry(loopback, guest, "a" * 64, local_store_without_redirects=True)


class PinnedRegistryTests(unittest.TestCase):
    """Exercise real verification with stubbed registry transport boundaries."""

    def setUp(self):
        self.binding = _binding()
        self.transport = mock.Mock()
        self.transport.source_manifest.return_value = MANIFEST
        self.transport.source_config.return_value = CONFIG
        self.transport.local_manifest.side_effect = self._read_local_manifest
        self.transport.local_config.return_value = CONFIG
        self.transport.local_blob_present.return_value = True
        self.transport.copy.side_effect = self._copy
        self.local = {}

    def _read_local_manifest(self, _registry, repository, reference):
        return self.local.get((repository, reference))

    def _copy(self, _source, _registry, alias):
        repository, _, tag = alias.partition(":")
        self.local[repository, tag or "latest"] = MANIFEST
        self.local[repository, PIN] = MANIFEST

    def _stage(self, declarations, mode="missing", limit=4096):
        batch = registry.preflight_pinned_images(declarations, self.transport, mode=mode)
        return registry.stage_pinned_images(
            batch, self.binding, self.transport, max_declared_blob_bytes=limit,
        )

    def test_shared_stage_preserves_logical_alias_and_verifies_physical_destination(self):
        """Physical cache tags and immutable refs retain logical consumer bindings."""
        declaration = _declaration()
        self.binding = registry.SharedRegistry("127.0.0.1:5000", "continuum/course")
        staged, = self._stage((declaration,))
        destination = self.transport.copy.call_args.args[2]
        self.assertRegex(destination, r"^continuum/course/workloads/proof:sha256-[0-9a-f]{64}$")
        self.assertEqual(staged.local_name, "proof:stable")
        self.assertEqual(staged.immutable_ref,
                         "127.0.0.1:5000/continuum/course/workloads/proof@" + PIN)
        self.transport.copy.reset_mock()
        self._stage((declaration,), limit=0)
        self.transport.copy.assert_not_called()
        self.local[destination.partition(":")[0], destination.partition(":")[2]] += b" "
        self._stage((declaration,))
        self.transport.copy.assert_called_once()

    def test_shared_software_cohort_ignores_execution_identity_and_source_path(self):
        """Moving the same software content keeps the stock-tag cohort stable."""
        first = replace(_declaration(alias="kube-proxy:v1.27.0"), owner="software.module:kube")
        second = replace(first, role="pause", local_name="pause:3.9")
        original = registry.SharedRegistry("127.0.0.1:5000", "continuum/course", (first, second))
        moved = tuple(replace(item, owner="software.module:new", target_vm_ids=(9,),
                              source_ref="oci-archive:/elsewhere/source.tar@" + PIN)
                      for item in (second, first))
        relocated = registry.SharedRegistry("127.0.0.1:5000", "continuum/course", moved)
        self.assertEqual(original.software_repository, relocated.software_repository)
        self.assertRegex(original.software_repository,
                         r"^127.0.0.1:5000/continuum/course/software/[0-9a-f]{64}$")
        self.assertEqual(original.destination(first),
                         original.software_repository.split("/", 1)[1] + "/kube-proxy:v1.27.0")
        changed = registry.SharedRegistry("127.0.0.1:5000", "continuum/course",
                                         (replace(first, platform="linux/arm64"), second))
        self.assertNotEqual(original.software_repository, changed.software_repository)

    def test_shared_namespace_and_loopback_are_strict(self):
        """Shared writes cannot escape the explicit safe loopback repository prefix."""
        for namespace in ("course", "continuum", "continuum/../course", "continuum/Course",
                          "continuum/course/", "continuum/course:tag", "continuum//course"):
            with self.subTest(namespace=namespace), self.assertRaises(ValueError):
                registry.SharedRegistry("127.0.0.1:5000", namespace)
        for authority in ("localhost:5000", "192.0.2.1:5000", "127.0.0.1:0",
                          "127.0.0.1:5000/path"):
            with self.subTest(authority=authority), self.assertRaises(ValueError):
                registry.SharedRegistry(authority, "continuum/course")

    def _shared_software(self):
        declaration = replace(_declaration(alias="kube-proxy:v1.27.0"),
                              owner="software.module:kube")
        self.binding = registry.SharedRegistry("127.0.0.1:5000", "continuum/course",
                                               (declaration,))
        return declaration

    def test_shared_software_tag_conflict_prevents_all_writes(self):
        """One foreign software tag stops even an earlier missing workload alias."""
        declaration = self._shared_software()
        repository, _, tag = self.binding.destination(declaration).partition(":")
        self.local[repository, tag] = MANIFEST + b" "
        for mode in ("missing", "all"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "conflict"):
                self._stage((_declaration(alias="first:stable"), declaration), mode)
            self.transport.copy.assert_not_called()

    def test_shared_software_hit_checks_one_tag_and_the_immutable_image(self):
        """The conflict check and cache decision use the same tag observation."""
        declaration = self._shared_software()
        destination = self.binding.destination(declaration)
        self._copy(SOURCE, self.binding, destination)
        repository, _, tag = destination.partition(":")
        staged, = self._stage((declaration,), limit=0)
        self.assertEqual(self.transport.local_manifest.call_args_list, [
            mock.call(self.binding, repository, tag),
            mock.call(self.binding, repository, PIN),
        ])
        self.transport.local_config.assert_called_once_with(self.binding, repository, _sha(CONFIG))
        self.transport.local_blob_present.assert_called_once_with(
            self.binding, repository, staged.identity.layers[0],
        )
        self.transport.copy.assert_not_called()

        self.transport.local_blob_present.return_value = False
        with self.assertRaisesRegex(ValueError, "Cannot verify staged"):
            self._stage((declaration,))
        self.transport.copy.assert_called_once_with(SOURCE, self.binding, destination)

    def test_shared_preflight_is_read_only_and_refuses_redirect_or_missing_api(self):
        """The operator API admission is bounded and never follows a redirect."""
        binding = registry.SharedRegistry("127.0.0.1:5000", "continuum/course")
        with mock.patch.object(registry, "_capture", return_value=b"{}200") as capture:
            registry.preflight_shared_registry(binding)
            argv = capture.call_args.args[0]
            self.assertEqual(argv[-1], "http://127.0.0.1:5000/v2/")
            self.assertNotIn("--location", argv)
            self.assertIn("--max-time", argv)
            for result in (b"307", b"404", b"401", b"500"):
                capture.return_value = result
                with self.assertRaises(RuntimeError):
                    registry.preflight_shared_registry(binding)

    def test_known_translation_indexes_stage_only_the_exact_runnable_leaf(self):
        """Real public metadata authenticates both known mappings without fetching layers."""
        fixtures = Path(__file__).resolve().parents[1]/'fixtures/text_translation'
        for role, pin in TRANSLATION_PINS.items():
            with self.subTest(role=role):
                manifest = (fixtures/(role+'.manifest.json')).read_bytes()
                config = (fixtures/(role+'.config.json')).read_bytes()
                declaration = ImageDeclaration(
                    'benchmark.stage:translation', role, pin['source_ref'],
                    'text_translation_'+role+'_en-nl-8aad73b-r1', (1,), 'linux/amd64',
                    pin['config_digest'])
                leaf = declaration.source_manifest_digest
                source = pin['source_ref'].partition('@')[0]+'@'+leaf
                self.local = {}
                self.transport.reset_mock()
                self.transport.source_manifest.side_effect = {source: manifest}.get
                self.transport.source_config.return_value = config
                self.transport.local_config.return_value = config

                def copy(_source, _registry, alias, raw=manifest, digest=leaf):
                    self.local[alias, 'latest'] = raw
                    self.local[alias, digest] = raw

                self.transport.copy.side_effect = copy
                batch = registry.preflight_pinned_images(
                    (declaration,), self.transport, mode='missing')
                staged, = registry.stage_pinned_images(
                    batch, self.binding, self.transport, max_declared_blob_bytes=1024**3)
                self.assertEqual(staged.identity.manifest_digest, leaf)
                self.assertEqual(staged.identity.config_digest, pin['config_digest'])
                self.assertEqual(batch.declarations[0].source_ref, pin['source_ref'])
                self.transport.source_manifest.assert_called_once_with(source)
                self.transport.source_config.assert_called_once_with(source, pin['config_digest'])
                self.transport.copy.assert_called_once_with(source, self.binding,
                                                            declaration.local_name)
                self.transport.copy.reset_mock()
                self.transport.local_manifest.reset_mock()
                self.transport.source_config.return_value = b'{}'
                with self.assertRaises(ValueError):
                    registry.preflight_pinned_images((declaration,), self.transport, mode='missing')
                self.transport.copy.assert_not_called()
                self.transport.local_manifest.assert_not_called()

    def test_index_metadata_never_becomes_a_runnable_leaf_or_cache_write(self):
        """A known mapping cannot accept index bytes, and unknown indexes remain unsupported."""
        index = json.dumps({'schemaVersion': 2,
                            'mediaType': 'application/vnd.oci.image.index.v1+json',
                            'manifests': []}).encode()
        pin = TRANSLATION_PINS['publisher']
        declarations = (
            ImageDeclaration('benchmark.stage:translation', 'publisher', pin['source_ref'],
                             'text_translation_publisher_en-nl-8aad73b-r1', (1,),
                             'linux/amd64', pin['config_digest']),
            replace(_declaration(), source_ref='docker.io/example/index@'+_sha(index)),
        )
        self.transport.source_manifest.side_effect = None
        self.transport.source_manifest.return_value = index
        for declaration in declarations:
            with self.subTest(source=declaration.source_ref), self.assertRaises(ValueError):
                registry.preflight_pinned_images((declaration,), self.transport, mode='missing')
        self.transport.copy.assert_not_called()
        self.transport.local_manifest.assert_not_called()

    def test_unknown_config_is_authenticated_before_any_cache_access(self):
        """A rejected origin leaves the destination untouched."""
        self.transport.source_config.return_value = CONFIG + b" "
        with self.assertRaisesRegex(ValueError, "config digest"):
            self._stage([_declaration()])
        self.transport.local_manifest.assert_not_called()
        self.transport.copy.assert_not_called()

    def test_preflight_resolves_all_unknown_origins_before_any_registry_access(self):
        """RUN can authenticate source pins before it performs any local lifecycle action."""
        batch = registry.preflight_pinned_images([_declaration()], self.transport, mode="missing")
        self.transport.local_manifest.assert_not_called()
        self.transport.copy.assert_not_called()
        self.transport.source_manifest.assert_called_once_with(SOURCE)
        registry.stage_pinned_images(
            batch, self.binding, self.transport, max_declared_blob_bytes=4096,
        )
        self.transport.source_manifest.assert_called_once_with(SOURCE)

    def test_verified_warm_hit_authenticates_origin_and_never_copies(self):
        """A config constraint still requires online origin proof before cache access."""
        self._copy(SOURCE, self.binding, "proof:stable")
        staged = self._stage([_declaration(config_digest=_sha(CONFIG))])
        self.assertEqual(staged[0].immutable_ref, f"192.0.2.1:5000/proof@{PIN}")
        self.assertEqual(staged[0].identity.config_digest, _sha(CONFIG))
        self.transport.source_manifest.assert_called_once_with(SOURCE)
        self.transport.copy.assert_not_called()
        self.assertEqual(
            [call.args[-1] for call in self.transport.local_manifest.call_args_list],
            ["stable", PIN],
        )
        self.transport.local_blob_present.assert_called_once_with(
            self.binding, "proof", staged[0].identity.layers[0],
        )

    def test_refresh_with_one_verified_and_one_stale_tag(self):
        """Only all mode recopies the verified tag in a mixed batch."""
        self._copy(SOURCE, self.binding, "proof:cached")
        self.local["proof", "stale"] = MANIFEST + b"\n"
        declarations = [_declaration(alias="proof:cached"), _declaration("other", "proof:stale")]
        staged = self._stage(declarations)
        self.transport.copy.assert_called_once_with(SOURCE, self.binding, "proof:stale")
        self.assertEqual(len(staged), 2)
        self.assertEqual({item.identity.manifest_digest for item in staged}, {PIN})

        self.transport.copy.reset_mock()
        self.assertEqual(self._stage(declarations, "all"), staged)
        self.assertCountEqual(
            self.transport.copy.call_args_list,
            [mock.call(SOURCE, self.binding, alias) for alias in ("proof:cached", "proof:stale")],
        )

    def test_known_config_constraint_cannot_replace_live_source_proof(self):
        """A malformed second origin blocks every cache read and copy."""
        other = ImageDeclaration(
            "benchmark.stage:proof", "other", SOURCE.replace("/proof@", "/other@"),
            "other:stable", (1,), "linux/amd64", _sha(CONFIG),
        )
        self.transport.source_manifest.side_effect = [MANIFEST, MANIFEST + b"\n"]
        with self.assertRaisesRegex(ValueError, "manifest digest"):
            self._stage([_declaration(config_digest=_sha(CONFIG)), other])
        self.transport.local_manifest.assert_not_called()
        self.transport.copy.assert_not_called()

    def test_binding_requires_explicit_owned_daemon_and_local_store_proof(self):
        """Matching authority and port alone cannot admit a registry."""
        with self.assertRaises(ValueError):
            registry.OwnedRegistry(
                "127.0.0.1:5000", "192.0.2.1:5000", "a" * 64,
                local_store_without_redirects=False,
            )
        with self.assertRaises(ValueError):
            registry.OwnedRegistry(
                "127.0.0.1:5000", "192.0.2.1:5000", "invalid",
                local_store_without_redirects=True,
            )

    def test_stale_alias_and_missing_blobs_are_repaired(self):
        """Digest availability alone cannot hide a stale alias or incomplete image."""
        self.local["proof", "stable"] = MANIFEST + b"\n"
        self.local["proof", PIN] = MANIFEST
        self._stage([_declaration(config_digest=_sha(CONFIG))])
        self.transport.copy.assert_called_once_with(SOURCE, self.binding, "proof:stable")
        self.transport.copy.reset_mock()
        self.transport.local_blob_present.side_effect = [False, True]
        self._stage([_declaration(config_digest=_sha(CONFIG))])
        self.transport.copy.assert_called_once()

    def test_deduplicates_roles_sharing_alias_and_refreshes_all(self):
        """Both roles share one immutable artifact and one copy in all mode."""
        self._copy(SOURCE, self.binding, "proof:stable")
        staged = self._stage([_declaration(), _declaration("endpoint")], "all")
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0].bindings, (
            ("benchmark.stage:proof", "endpoint"), ("benchmark.stage:proof", "worker"),
        ))
        self.transport.source_manifest.assert_called_once_with(SOURCE)
        self.transport.copy.assert_called_once()

    def test_failure_after_first_copy_returns_no_partial_batch(self):
        """A successful first alias cannot be used when the second fails verification."""
        self.transport.copy.side_effect = lambda source, binding, alias: (
            self._copy(source, binding, alias) if alias == "one:stable" else None
        )
        with self.assertRaisesRegex(ValueError, "two:stable"):
            self._stage([_declaration(alias="one:stable"),
                         _declaration("worker2", alias="two:stable")])
        self.assertEqual(self.transport.copy.call_count, 2)
        self.transport.source_manifest.assert_called_once_with(SOURCE)

    def test_budget_and_non_loopback_destination_fail_closed(self):
        """Transfer budgets and the destination address gate all writes."""
        with self.assertRaisesRegex(ValueError, "declared blob budget"):
            self._stage([_declaration()], limit=len(LAYER))
        self.transport.copy.assert_not_called()
        with self.assertRaises(ValueError):
            _binding(loopback="192.0.2.3:5000")
        with self.assertRaises(ValueError):
            _binding(guest="192.0.2.1:5001")
        with self.assertRaises(ValueError):
            _binding(guest="registry:5000/path")

    def test_transport_failure_does_not_trigger_copy(self):
        """An unavailable registry is different from a confirmed cache miss."""
        self.transport.local_manifest.side_effect = RuntimeError("registry returned 403")
        with self.assertRaisesRegex(RuntimeError, "403"):
            self._stage([_declaration(config_digest=_sha(CONFIG))])
        self.transport.copy.assert_not_called()


class MixedPlatformRegistryTests(unittest.TestCase):
    """Exercise the existing metadata/staging pipeline without image or guest execution."""

    def setUp(self):
        self.binding = _binding()
        self.linux = ImageDeclaration(
            "software.module:base", "base", SOURCE, "base", (1, 2), "linux/amd64", _sha(CONFIG)
        )
        self.wasm = ImageDeclaration(
            "benchmark.stage:workload",
            "worker",
            "docker.io/example/wasm@" + _sha(WASI_MANIFEST),
            "wasm",
            (2, 4),
            "wasi/wasm",
            _sha(WASI_CONFIG),
        )
        self.blobs = {
            SOURCE: (MANIFEST, CONFIG),
            self.wasm.source_ref: (WASI_MANIFEST, WASI_CONFIG),
        }
        self.events, self.local, self.configs = [], {}, {}
        self.transport = mock.Mock()
        self.transport.source_manifest.side_effect = self.source_manifest
        self.transport.source_config.side_effect = lambda source, _digest: self.blobs[source][1]
        self.transport.local_manifest.side_effect = lambda _r, repo, ref: self.local.get(
            (repo, ref)
        )
        self.transport.local_config.side_effect = lambda _r, repo, _digest: self.configs.get(repo)
        self.transport.local_blob_present.return_value = True
        self.transport.copy.side_effect = self.copy

    def source_manifest(self, source):
        """Observe origin ordering independently of the registry implementation."""
        self.events.append(("source", source))
        return self.blobs[source][0]

    def copy(self, source, _binding_value, alias):
        """Populate only metadata in a fake owned registry, retaining both lookup paths."""
        self.events.append(("copy", alias))
        manifest, config = self.blobs[source]
        repo, _, tag = alias.partition(":")
        self.local[repo, tag or "latest"] = manifest
        self.local[repo, _sha(manifest)] = manifest
        self.configs[repo] = config

    def batch(self, declarations=None, mode="missing"):
        """Use real origin verification rather than constructed typed identities."""
        return registry.preflight_pinned_images(
            (self.linux, self.wasm) if declarations is None else declarations,
            self.transport,
            mode=mode,
        )

    def test_mixed_source_preflight_budget_stage_and_shared_role_bindings(self):
        """Charge once per alias and preserve all bindings across platforms."""
        shared = replace(self.wasm, role="other", target_vm_ids=(4,))
        batch = self.batch((self.linux, self.wasm, shared))
        self.transport.local_manifest.assert_not_called()
        self.transport.copy.assert_not_called()
        self.assertEqual({key[1] for key in batch.sources}, {"linux/amd64", "wasi/wasm"})
        budget = len(CONFIG) + len(LAYER) + len(WASI_CONFIG) + 462217
        with self.assertRaisesRegex(ValueError, "declared blob budget"):
            registry.require_cold_blob_budget(batch, max_declared_blob_bytes=budget - 1)
        with self.assertRaisesRegex(ValueError, "declared blob budget"):
            registry.stage_pinned_images(
                batch, self.binding, self.transport, max_declared_blob_bytes=budget - 1
            )
        self.transport.copy.assert_not_called()
        self.assertEqual(
            registry.require_cold_blob_budget(batch, max_declared_blob_bytes=budget), budget
        )
        staged = registry.stage_pinned_images(
            batch, self.binding, self.transport, max_declared_blob_bytes=budget
        )
        self.assertEqual([event[0] for event in self.events], ["source", "source", "copy", "copy"])
        self.assertEqual(
            [image.identity.platform for image in staged], ["linux/amd64", "wasi/wasm"]
        )
        self.assertEqual(
            staged[1].bindings, ((self.wasm.owner, "other"), (self.wasm.owner, "worker"))
        )
        self.assertEqual(staged[1].identity.config_digest, self.wasm.expected_config_digest)
        self.assertEqual(
            staged[1].immutable_ref, self.binding.guest_authority + "/wasm@" + _sha(WASI_MANIFEST)
        )
        self.transport.copy.reset_mock()
        registry.stage_pinned_images(
            self.batch(), self.binding, self.transport, max_declared_blob_bytes=0
        )
        self.transport.copy.assert_not_called()

    def test_wasi_source_platform_and_index_fail_before_cache_or_copy(self):
        """Refuse the wrong platform or an index before accessing the destination."""
        for mismatch in (
            replace(self.linux, platform="wasi/wasm"),
            replace(self.wasm, platform="linux/amd64"),
        ):
            with self.subTest(platform=mismatch.platform), self.assertRaisesRegex(
                ValueError, "platform"
            ):
                self.batch((mismatch,))
        index = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [],
            }
        ).encode()
        pin = replace(self.wasm, source_ref="docker.io/example/index@" + _sha(index))
        self.blobs[pin.source_ref] = index, WASI_CONFIG
        with self.assertRaisesRegex(ValueError, "runnable"):
            self.batch((pin,))
        self.transport.local_manifest.assert_not_called()
        self.transport.copy.assert_not_called()

    def test_source_cache_key_cannot_reuse_linux_proof_as_wasi_for_the_same_leaf(self):
        """Platform is part of the source proof key, even with identical source/config pins."""
        mismatched = replace(
            self.linux,
            owner="software.module:z",
            role="wasm",
            local_name="wasm",
            platform="wasi/wasm",
        )
        with self.assertRaisesRegex(ValueError, "platform"):
            self.batch((self.linux, mismatched))
        self.assertEqual(self.transport.source_manifest.call_count, 2)
        self.transport.local_manifest.assert_not_called()
        self.transport.copy.assert_not_called()

    def test_wasi_stale_metadata_missing_blob_and_refresh_need_exact_postcopy_identity(self):
        """Verify the repaired Wasm image even when a refresh was requested."""
        for stale in ("manifest", "platform", "blob", "all"):
            with self.subTest(stale=stale):
                self.copy(self.wasm.source_ref, self.binding, "wasm")
                if stale == "manifest":
                    self.local["wasm", "latest"] += b" "
                elif stale == "platform":
                    self.configs["wasm"] = WASI_CONFIG.replace(b'"wasi"', b'"linux"')
                self.transport.copy.reset_mock()
                self.transport.local_blob_present.side_effect = (
                    [False, True] if stale == "blob" else None
                )
                staged = registry.stage_pinned_images(
                    self.batch((self.wasm,), mode="all" if stale == "all" else "missing"),
                    self.binding,
                    self.transport,
                    max_declared_blob_bytes=500000,
                )
                self.assertEqual(staged[0].identity.platform, "wasi/wasm")
                self.transport.copy.assert_called_once()
        self.transport.local_blob_present.side_effect = None
        self.transport.copy.side_effect = lambda *_args: None
        self.local["wasm", "latest"] = MANIFEST
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            registry.stage_pinned_images(
                self.batch((self.wasm,)),
                self.binding,
                self.transport,
                max_declared_blob_bytes=500000,
            )


class BoundedCommandTests(unittest.TestCase):
    """Exercise real subprocess behavior independently of the pinned executable."""

    def test_preserves_raw_output_and_rejects_excess_or_timeout(self):
        """Raw capture preserves trailing whitespace and stops bounded failures."""
        # pylint: disable=protected-access
        command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\x00a\\n ')"]
        self.assertEqual(registry._capture(command, {}, 5, 10), b"\x00a\n ")
        with self.assertRaisesRegex(RuntimeError, "output limit"):
            registry._capture(command, {}, 5, 2)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            registry._capture([sys.executable, "-c", "import time; time.sleep(2)"], {}, 0.1, 10)
        with self.assertRaisesRegex(RuntimeError, "status 4"):
            registry._capture([sys.executable, "-c", "raise SystemExit(4)"], {}, 5, 10)

    def test_regctl_is_pinned_and_scopes_the_insecure_override_to_owned_loopback(self):
        """The invocation imports no Docker credentials and confines HTTP to loopback."""
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "regctl"
            binary.write_bytes(b"fixture")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                with registry.RegctlTransport(binary):
                    self.fail("An unpinned tool must not open")
            fixture_sha = hashlib.sha256(b"fixture").hexdigest()
            binding = _binding()
            with mock.patch.object(registry, "_capture") as capture:
                invoked = []

                def inspect(argv, env, _timeout, _limit):
                    executable = Path(argv[0])
                    invoked.append(executable)
                    self.assertNotEqual(executable, binary)
                    self.assertEqual(executable.read_bytes(), b"fixture")
                    self.assertEqual(executable.parent.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(argv[1:], [
                        "--host", "reg=docker.io,tls=enabled",
                        "--host", "reg=127.0.0.1:5000,tls=disabled", "image", "copy",
                        "--force-recursive", SOURCE, "127.0.0.1:5000/proof:stable",
                    ])
                    self.assertEqual(set(env), {"REGCTL_CONFIG"})
                    self.assertEqual(json.loads(Path(env["REGCTL_CONFIG"]).read_bytes()), {
                        "incDockerCred": False, "incDockerCert": False,
                    })
                    return b""

                capture.side_effect = inspect
                with mock.patch.object(registry, "REGCTL_SHA256", fixture_sha):
                    with registry.RegctlTransport(binary) as transport:
                        binary.write_bytes(b"replacement")
                        transport.copy(SOURCE, binding, "proof:stable")
                    with self.assertRaisesRegex(RuntimeError, "not open"):
                        transport.copy(SOURCE, binding, "proof:stable")
                self.assertFalse(invoked[0].exists())
            capture.assert_called_once()

    def test_regctl_rejects_loopback_alias_before_running_any_command(self):
        """The transport independently applies the typed external authority policy."""
        transport = registry.RegctlTransport(Path("/unused/pinned-regctl"))
        with mock.patch.object(transport, "_run") as run:
            with self.assertRaisesRegex(ValueError, "loopback"):
                transport.source_manifest(SOURCE.replace("docker.io", "127.0.0.2"))
            run.assert_not_called()

    def test_owned_registry_reads_distinguish_missing_and_failed(self):
        """Loopback read classifies 404 as missing and rejects a failed HTTP status."""
        binding = _binding()
        with mock.patch.object(registry, "_capture", side_effect=[
            MANIFEST + b"200", b"404", b"403",
            b"HTTP/1.1 200 OK\r\nContent-Length: 9999999\r\n\r\n200",
        ]) as capture:
            transport = registry.RegctlTransport
            self.assertEqual(transport.local_manifest(binding, "proof", "stable"), MANIFEST)
            self.assertIsNone(transport.local_manifest(binding, "proof", PIN))
            with self.assertRaisesRegex(RuntimeError, "403"):
                transport.local_config(binding, "proof", _sha(CONFIG))
            layer = registry.oci.BlobDescriptor(_sha(LAYER), 9_999_999, "media")
            self.assertTrue(transport.local_blob_present(binding, "proof", layer))
            self.assertNotIn("--max-filesize", capture.call_args.args[0])
