"""Legacy local image prefetch, registry refresh and base preload."""

import copy
import json
import unittest
from unittest import mock

from infrastructure import image_registry as image_registry_module
from infrastructure import machine as machine_module
from infrastructure.machine import Machine
from input.configuration import image_requirements
from tests.unit.image_fixtures import none_software_domain


class ImagePrefetchFlowTests(unittest.TestCase):
    def _process_result(self, output=None, error=None):
        return [(output or [], error or [])]

    def _digest_requirement(self, source_ref, local_name):
        return {
            "source_ref": source_ref,
            "local_name": local_name,
            "owners": ["benchmark.stage:text-translation"],
            "tier_targets": ["cloud", "endpoint"],
        }

    def _manifest_payload(self, config_digest, media_type=None):
        manifest_media_type = media_type or "application/vnd.oci.image.manifest.v1+json"
        if manifest_media_type == "application/vnd.docker.distribution.manifest.v2+json":
            config_media_type = "application/vnd.docker.container.image.v1+json"
        else:
            config_media_type = "application/vnd.oci.image.config.v1+json"
        return {
            "schemaVersion": 2,
            "mediaType": manifest_media_type,
            "config": {
                "mediaType": config_media_type,
                "digest": config_digest,
                "size": 1,
            },
            "layers": [],
        }

    def _local_registry_machine(self, repo_name, manifest_responses, tags=None):
        responses = list(manifest_responses)
        manifest_digest = "sha256:%s" % ("b" * 64)
        machine = mock.Mock()

        def process(_config, command, **_kwargs):
            if command[0] == "docker":
                return self._process_result(["ok"])
            self.assertEqual(command[0], "curl")
            self.assertTrue(command[-1].startswith("127.0.0.1:5000/v2/"))
            if command[-1].endswith("/v2/_catalog"):
                return self._process_result(
                    [json.dumps({"repositories": [repo_name]})]
                )
            if command[-1].endswith("/%s/tags/list" % repo_name):
                return self._process_result(
                    [json.dumps({"name": repo_name, "tags": tags or ["latest"]})]
                )
            if "/%s/manifests/" % repo_name in command[-1]:
                if "-I" in command:
                    return self._process_result(
                        ["Docker-Content-Digest: %s" % manifest_digest]
                    )
                self.assertTrue(command[-1].endswith("/manifests/%s" % manifest_digest))
                response = responses.pop(0) if responses else None
                if response is None:
                    return self._process_result([])
                if not isinstance(response, str):
                    response = json.dumps(response)
                output = response.split("\n")
                if output and output[-1] == "":
                    output = output[:-1]
                return self._process_result(output)
            self.fail("Unexpected local registry command: %r" % (command,))

        machine.process.side_effect = process
        return machine

    def _text_translation_digest_requirements(self):
        return (
            (
                "redplanet00/continuum-text-translation-publisher"
                "@sha256:502142b93182c63f1225165f44d0308537aac95ee75a99b6f0ba19e668f6f6bf",
                "text_translation_publisher_en-nl-8aad73b-r1",
                "sha256:5fab1472b1ba67c56b86dcb48c7d9aeee270604a42514f0edf6f853988f57cfe",
            ),
            (
                "redplanet00/continuum-text-translation-subscriber"
                "@sha256:9aac61a0a1f0fe8938db7283b7f09ab9f9c5f84d95467fa267e9ca3220aabd26",
                "text_translation_subscriber_en-nl-8aad73b-r1",
                "sha256:8973a8d27ba02c08b5dbbc43329a1c8f54c56a887945e3520cc10bab63167417",
            ),
        )

    def test_docker_registry_skips_when_no_requirements(self):
        machine = mock.Mock()
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["software"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [],
        }
        requirements = image_registry_module.docker_registry(config, [machine])
        self.assertEqual(requirements, [])
        machine.process.assert_not_called()

    def test_wrong_text_translation_cache_identity_refreshes_each_pinned_source(self):
        wrong_digest = "sha256:%s" % ("0" * 64)
        for source_ref, local_name, expected_digest in self._text_translation_digest_requirements():
            with self.subTest(source_ref=source_ref):
                machine = self._local_registry_machine(
                    local_name,
                    [
                        self._manifest_payload(wrong_digest),
                        self._manifest_payload(expected_digest),
                    ],
                )
                config = {
                    "registry": "127.0.0.1:5000",
                    "domains": {"run": {"targets": ["application"], "registry_refresh": "missing"}},
                    "prefetch_image_requirements": [
                        self._digest_requirement(source_ref, local_name)
                    ],
                }

                image_registry_module.docker_registry(config, [machine])

                commands = [call.args[1] for call in machine.process.call_args_list]
                self.assertIn(["docker", "pull", source_ref], commands)
                manifest_commands = [
                    command for command in commands if "/manifests/latest" in command[-1]
                ]
                self.assertEqual(len(manifest_commands), 2)

    def test_matching_digest_cache_identity_reuses_oci_and_docker_manifests(self):
        source_ref, local_name, expected_digest = self._text_translation_digest_requirements()[0]
        media_types = (
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        )
        for media_type in media_types:
            with self.subTest(media_type=media_type):
                machine = self._local_registry_machine(
                    local_name,
                    [self._manifest_payload(expected_digest, media_type=media_type)],
                )
                config = {
                    "registry": "127.0.0.1:5000",
                    "domains": {"run": {"targets": ["application"], "registry_refresh": "missing"}},
                    "prefetch_image_requirements": [
                        self._digest_requirement(source_ref, local_name)
                    ],
                }

                image_registry_module.docker_registry(config, [machine])

                commands = [call.args[1] for call in machine.process.call_args_list]
                self.assertFalse(any(command[0] == "docker" for command in commands))
                manifest_command = next(
                    command for command in commands if "/manifests/latest" in command[-1]
                )
                self.assertEqual(
                    manifest_command[:5], ["curl", "-fsS", "-I", "-H", mock.ANY]
                )
                immutable_ref = config["verified_runtime_image_refs"][local_name]
                self.assertEqual(
                    immutable_ref,
                    "127.0.0.1:5000/%s@sha256:%s"
                    % (local_name, "b" * 64),
                )

    def test_guest_pull_reports_https_failure_without_daemon_changes(self):
        """Keep the original error and identify the affected base guest."""
        name = "base_endpoint_none_0_operator"
        machine = mock.Mock(base_names=[name], base_ips=["192.0.2.7"])
        failure = "server gave HTTP response to HTTPS client"
        machine.process.return_value = self._process_result(error=[failure])
        config = {
            "registry": "127.0.0.1:5000",
            "prefetch_image_requirements": [self._digest_requirement("example/image", "image")],
        }
        with self.assertLogs(level="WARNING") as logs, self.assertRaises(SystemExit) as raised:
            image_registry_module.docker_pull(config, [machine], ["base_endpoint_none"])
        self.assertEqual(raised.exception.code, 1)
        machine.process.assert_called_once_with(
            config, [["docker", "pull", "127.0.0.1:5000/image"]], ssh=[name + "@192.0.2.7"]
        )
        self.assertEqual(logs.output, [
            f"ERROR:root:Docker pull failed on {name}@192.0.2.7: {failure}"
        ])

    def test_qemu_preload_accepts_multiline_manifest_from_machine_output(self):
        """Keep real Machine line splitting at the QEMU preload identity boundary."""
        manifest_digest = "sha256:" + "b" * 64
        config_digest = "sha256:" + "a" * 64
        families = {
            "application/vnd.oci.image.manifest.v1+json": (
                "application/vnd.oci.image.layer.v1.tar+gzip"
            ),
            "application/vnd.docker.distribution.manifest.v2+json": (
                "application/vnd.docker.image.rootfs.diff.tar.gzip"
            ),
        }
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"software": none_software_domain()},
            "prefetch_image_requirements": [
                self._digest_requirement("example/image:mutable", "image:mutable")
            ],
        }
        accept = (
            "Accept: application/vnd.docker.distribution.manifest.v2+json, "
            "application/vnd.oci.image.manifest.v1+json"
        )
        for media_type, layer_type in families.items():
            with self.subTest(media_type=media_type):
                manifest = self._manifest_payload(config_digest, media_type)
                manifest["layers"] = [{
                    "mediaType": layer_type, "digest": "sha256:" + "c" * 64, "size": 2,
                }]
                children = [mock.Mock(returncode=0), mock.Mock(returncode=0)]
                children[0].communicate.return_value = (
                    ("Docker-Content-Digest: %s\n" % manifest_digest).encode("utf-8"), b""
                )
                children[1].communicate.return_value = (
                    (json.dumps(manifest, indent=2) + "\n").encode("utf-8"), b""
                )
                with mock.patch.object(machine_module.subprocess, "Popen",
                                       side_effect=children) as popen:
                    identities = image_registry_module.qemu_base_preload_identities(
                        config, [Machine("local", True)],
                        "base_endpoint_none_np1_mm0_0_matthijs",
                    )
                self.assertEqual(identities, [{
                    "image": "127.0.0.1:5000/image:mutable",
                    "manifest_digest": manifest_digest, "config_digest": config_digest,
                }])
                self.assertEqual([call.args[0] for call in popen.call_args_list], [
                    ["curl", "-fsS", "-I", "-H", accept,
                     "127.0.0.1:5000/v2/image/manifests/mutable"],
                    ["curl", "-fsS", "-H", accept,
                     "127.0.0.1:5000/v2/image/manifests/" + manifest_digest],
                ])

    def test_manifest_identity_consumes_complete_json_body(self):
        """Accept full valid bodies and reject malformed or additional JSON data."""
        # pylint: disable=protected-access
        config = {"registry": "127.0.0.1:5000"}
        config_digest = "sha256:" + "a" * 64
        manifest_digest = "sha256:" + "b" * 64
        media_types = (
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        )
        for media_type in media_types:
            manifest = self._manifest_payload(config_digest, media_type)
            compact = json.dumps(manifest)
            cases = {
                "empty": ("", None),
                "whitespace": (" \n\t\n", None),
                "truncated": ('{\n  "schemaVersion": 2,\n', None),
                "malformed": ('{\n  invalid\n}', None),
                "trailing-garbage": (compact + "\ninvalid", None),
                "second-json-value": (compact + '\n{"extra": true}', None),
                "compact": (compact, (manifest_digest, config_digest)),
                "trailing-whitespace": (compact + "\n \t\n", (manifest_digest, config_digest)),
                "multiline": (json.dumps(manifest, indent=2) + "\n",
                              (manifest_digest, config_digest)),
            }
            for label, (body, expected) in cases.items():
                with self.subTest(media_type=media_type, case=label):
                    machine = self._local_registry_machine("image", [body])
                    self.assertEqual(image_registry_module._registry_manifest_identity(
                        config, [machine], "image", "mutable"
                    ), expected)
        machine = mock.Mock()
        machine.process.side_effect = [
            self._process_result(["Docker-Content-Digest: %s" % manifest_digest]),
            self._process_result([compact], ["curl: transfer failed"]),
        ]
        self.assertIsNone(image_registry_module._registry_manifest_identity(
            config, [machine], "image", "mutable"
        ))

    def test_incomplete_digest_cache_manifests_are_missing(self):
        source_ref, local_name, expected_digest = self._text_translation_digest_requirements()[0]
        missing_field = object()
        valid_manifest = self._manifest_payload(expected_digest)
        valid_manifest_with_layer = copy.deepcopy(valid_manifest)
        valid_manifest_with_layer["layers"] = [
            {
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                "digest": "sha256:%s" % ("1" * 64),
                "size": 1,
            }
        ]

        def changed(base, path, value):
            payload = copy.deepcopy(base)
            target = payload
            for key in path[:-1]:
                target = target[key]
            if value is missing_field:
                target.pop(path[-1])
            else:
                target[path[-1]] = value
            return payload

        cases = {
            "missing-response": None,
            "malformed-json": "not-json",
            "index": {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [],
            },
            "schema-version-missing": changed(
                valid_manifest, ("schemaVersion",), missing_field
            ),
            "schema-version-wrong-value": changed(valid_manifest, ("schemaVersion",), 3),
            "schema-version-boolean": changed(valid_manifest, ("schemaVersion",), True),
            "schema-version-float": changed(valid_manifest, ("schemaVersion",), 2.0),
            "schema-version-string": changed(valid_manifest, ("schemaVersion",), "2"),
            "config-missing": changed(valid_manifest, ("config",), missing_field),
            "config-not-mapping": changed(valid_manifest, ("config",), []),
            "config-media-type-missing": changed(
                valid_manifest, ("config", "mediaType"), missing_field
            ),
            "config-media-type-empty": changed(valid_manifest, ("config", "mediaType"), ""),
            "config-media-type-whitespace": changed(
                valid_manifest, ("config", "mediaType"), " \t"
            ),
            "config-media-type-wrong-type": changed(
                valid_manifest, ("config", "mediaType"), 1
            ),
            "config-media-type-wrong-family": changed(
                valid_manifest,
                ("config", "mediaType"),
                "application/vnd.docker.container.image.v1+json",
            ),
            "config-digest-missing": changed(
                valid_manifest, ("config", "digest"), missing_field
            ),
            "config-digest-empty": changed(valid_manifest, ("config", "digest"), ""),
            "config-digest-whitespace": changed(
                valid_manifest, ("config", "digest"), " \t"
            ),
            "config-digest-wrong-type": changed(valid_manifest, ("config", "digest"), 1),
            "malformed-config-digest": self._manifest_payload("sha256:not-a-digest"),
            "config-size-missing": changed(
                valid_manifest, ("config", "size"), missing_field
            ),
            "config-size-negative": changed(valid_manifest, ("config", "size"), -1),
            "config-size-boolean": changed(valid_manifest, ("config", "size"), True),
            "config-size-float": changed(valid_manifest, ("config", "size"), 1.0),
            "config-size-string": changed(valid_manifest, ("config", "size"), "1"),
            "layers-missing": changed(valid_manifest, ("layers",), missing_field),
            "layers-null": changed(valid_manifest, ("layers",), None),
            "layers-mapping": changed(valid_manifest, ("layers",), {}),
            "layers-scalar": changed(valid_manifest, ("layers",), 1),
            "layer-not-mapping": changed(valid_manifest, ("layers",), [None]),
            "layer-media-type-missing": changed(
                valid_manifest_with_layer,
                ("layers", 0, "mediaType"),
                missing_field,
            ),
            "layer-media-type-empty": changed(
                valid_manifest_with_layer, ("layers", 0, "mediaType"), ""
            ),
            "layer-media-type-whitespace": changed(
                valid_manifest_with_layer, ("layers", 0, "mediaType"), " \t"
            ),
            "layer-media-type-wrong-type": changed(
                valid_manifest_with_layer, ("layers", 0, "mediaType"), 1
            ),
            "layer-media-type-wrong-family": changed(
                valid_manifest_with_layer,
                ("layers", 0, "mediaType"),
                "application/vnd.docker.image.rootfs.diff.tar.gzip",
            ),
            "layer-media-type-unknown": changed(
                valid_manifest_with_layer,
                ("layers", 0, "mediaType"),
                "application/vnd.example.layer",
            ),
            "layer-digest-missing": changed(
                valid_manifest_with_layer,
                ("layers", 0, "digest"),
                missing_field,
            ),
            "layer-digest-empty": changed(
                valid_manifest_with_layer, ("layers", 0, "digest"), ""
            ),
            "layer-digest-whitespace": changed(
                valid_manifest_with_layer, ("layers", 0, "digest"), " \t"
            ),
            "layer-digest-wrong-type": changed(
                valid_manifest_with_layer, ("layers", 0, "digest"), 1
            ),
            "layer-size-missing": changed(
                valid_manifest_with_layer, ("layers", 0, "size"), missing_field
            ),
            "layer-size-negative": changed(
                valid_manifest_with_layer, ("layers", 0, "size"), -1
            ),
            "layer-size-boolean": changed(
                valid_manifest_with_layer, ("layers", 0, "size"), True
            ),
            "layer-size-float": changed(
                valid_manifest_with_layer, ("layers", 0, "size"), 1.0
            ),
            "layer-size-string": changed(
                valid_manifest_with_layer, ("layers", 0, "size"), "1"
            ),
        }
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["application"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [self._digest_requirement(source_ref, local_name)],
        }
        for label, response in cases.items():
            with self.subTest(case=label):
                machine = self._local_registry_machine(local_name, [response])
                missing = image_registry_module.missing_cached_requirements(config, [machine])
                self.assertEqual(missing, config["prefetch_image_requirements"])
        self.assertEqual(
            image_requirements.expected_local_config_digest(source_ref), expected_digest
        )

    def test_manifest_descriptor_media_type_families_are_accepted(self):
        source_ref, local_name, expected_digest = self._text_translation_digest_requirements()[0]
        families = {
            "application/vnd.oci.image.manifest.v1+json": (
                "application/vnd.oci.image.config.v1+json",
                (
                    "application/vnd.oci.image.layer.v1.tar",
                    "application/vnd.oci.image.layer.v1.tar+gzip",
                    "application/vnd.oci.image.layer.v1.tar+zstd",
                    "application/vnd.oci.image.layer.nondistributable.v1.tar",
                    "application/vnd.oci.image.layer.nondistributable.v1.tar+gzip",
                    "application/vnd.oci.image.layer.nondistributable.v1.tar+zstd",
                ),
            ),
            "application/vnd.docker.distribution.manifest.v2+json": (
                "application/vnd.docker.container.image.v1+json",
                (
                    "application/vnd.docker.image.rootfs.diff.tar.gzip",
                    "application/vnd.docker.image.rootfs.foreign.diff.tar.gzip",
                ),
            ),
        }
        for manifest_type, (config_type, layer_types) in families.items():
            for layer_type in layer_types:
                with self.subTest(manifest_type=manifest_type, layer_type=layer_type):
                    manifest = self._manifest_payload(expected_digest, manifest_type)
                    manifest["config"]["mediaType"] = config_type
                    manifest["layers"] = [
                        {
                            "mediaType": layer_type,
                            "digest": "sha256:%s" % ("1" * 64),
                            "size": 1,
                        }
                    ]
                    machine = self._local_registry_machine(local_name, [manifest])
                    config = {
                        "registry": "127.0.0.1:5000",
                        "prefetch_image_requirements": [
                            self._digest_requirement(source_ref, local_name)
                        ],
                    }

                    self.assertEqual(
                        image_registry_module.missing_cached_requirements(config, [machine]),
                        [],
                    )

    def test_manifest_head_requires_one_valid_content_digest(self):
        source_ref, local_name, _expected_digest = self._text_translation_digest_requirements()[0]
        valid_digest = "sha256:%s" % ("b" * 64)
        cases = {
            "missing": [],
            "wrong-header": ["Content-Digest: %s" % valid_digest],
            "invalid": ["Docker-Content-Digest: sha256:not-a-digest"],
            "duplicate": [
                "Docker-Content-Digest: %s" % valid_digest,
                "docker-content-digest: %s" % valid_digest,
            ],
            "conflicting": [
                "Docker-Content-Digest: %s" % valid_digest,
                "Docker-Content-Digest: sha256:%s" % ("c" * 64),
            ],
        }
        for label, headers in cases.items():
            with self.subTest(case=label):
                machine = mock.Mock()
                machine.process.side_effect = [
                    self._process_result([json.dumps({"repositories": [local_name]})]),
                    self._process_result(
                        [json.dumps({"name": local_name, "tags": ["latest"]})]
                    ),
                    self._process_result(headers),
                ]
                config = {
                    "registry": "127.0.0.1:5000",
                    "prefetch_image_requirements": [
                        self._digest_requirement(source_ref, local_name)
                    ],
                }

                missing = image_registry_module.missing_cached_requirements(config, [machine])

                self.assertEqual(missing, config["prefetch_image_requirements"])
                self.assertEqual(len(machine.process.call_args_list), 3)

    def test_empty_layers_list_remains_a_valid_digest_cache_hit(self):
        source_ref, local_name, expected_digest = self._text_translation_digest_requirements()[0]
        manifest = self._manifest_payload(expected_digest)
        self.assertEqual(manifest["layers"], [])
        machine = self._local_registry_machine(local_name, [manifest])
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["application"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [self._digest_requirement(source_ref, local_name)],
        }

        missing = image_registry_module.missing_cached_requirements(config, [machine])

        self.assertEqual(missing, [])

    def test_refreshed_digest_identity_is_verified_and_failure_is_closed(self):
        source_ref, local_name, expected_digest = self._text_translation_digest_requirements()[0]
        wrong_digest = "sha256:%s" % ("0" * 64)
        incomplete_matching_manifest = self._manifest_payload(expected_digest)
        incomplete_matching_manifest["config"].pop("size")
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["application"], "registry_refresh": "all"}},
            "prefetch_image_requirements": [self._digest_requirement(source_ref, local_name)],
        }
        responses = {
            "wrong-digest": self._manifest_payload(wrong_digest),
            "incomplete-matching-manifest": incomplete_matching_manifest,
        }
        for label, response in responses.items():
            with self.subTest(case=label):
                machine = self._local_registry_machine(local_name, [response])

                with self.assertRaises(SystemExit):
                    image_registry_module.docker_registry(config, [machine])

                commands = [call.args[1] for call in machine.process.call_args_list]
                self.assertIn(["docker", "pull", source_ref], commands)
                self.assertTrue(any("/manifests/latest" in command[-1] for command in commands))

    def test_unknown_digest_pinned_source_is_refreshed_without_tag_cache_acceptance(self):
        source_ref = "registry.example/future@sha256:%s" % ("a" * 64)
        local_name = "future:latest"
        machine = self._local_registry_machine(local_name.split(":", 1)[0], [])
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["software"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [self._digest_requirement(source_ref, local_name)],
        }

        image_registry_module.docker_registry(config, [machine])

        commands = [call.args[1] for call in machine.process.call_args_list]
        self.assertIn(["docker", "pull", source_ref], commands)
        self.assertFalse(any("/tags/list" in command[-1] for command in commands))
        self.assertFalse(any("/manifests/" in command[-1] for command in commands))

    def test_malformed_expected_config_digest_fails_clearly(self):
        source_ref, local_name, _expected_digest = self._text_translation_digest_requirements()[0]
        machine = self._local_registry_machine(local_name, [])
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["application"], "registry_refresh": "all"}},
            "prefetch_image_requirements": [self._digest_requirement(source_ref, local_name)],
        }
        with mock.patch.dict(
            image_requirements._LOCAL_IMAGE_CONFIG_DIGEST_BY_SOURCE,
            {source_ref: "not-a-digest"},
        ):
            with self.assertRaisesRegex(ValueError, "Invalid expected local image-config digest"):
                image_registry_module.docker_registry(config, [machine])
        commands = [call.args[1] for call in machine.process.call_args_list]
        self.assertFalse(any(command[0] == "docker" for command in commands))

    def test_missing_and_registry_refresh_share_digest_cache_validity(self):
        source_ref, local_name, expected_digest = self._text_translation_digest_requirements()[0]
        wrong_digest = "sha256:%s" % ("0" * 64)
        cases = {
            "correct": self._manifest_payload(expected_digest),
            "incorrect": self._manifest_payload(wrong_digest),
            "unverifiable": {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [],
            },
        }
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["application"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [self._digest_requirement(source_ref, local_name)],
        }
        for label, cached_response in cases.items():
            with self.subTest(case=label):
                missing_machine = self._local_registry_machine(local_name, [cached_response])
                missing = image_registry_module.missing_cached_requirements(
                    config, [missing_machine]
                )

                refresh_responses = [cached_response]
                if label != "correct":
                    refresh_responses.append(self._manifest_payload(expected_digest))
                registry_machine = self._local_registry_machine(local_name, refresh_responses)
                image_registry_module.docker_registry(config, [registry_machine])
                commands = [call.args[1] for call in registry_machine.process.call_args_list]
                pulled = ["docker", "pull", source_ref] in commands

                self.assertEqual(bool(missing), pulled)

    def test_docker_registry_mode_missing_pulls_only_missing(self):
        machine = mock.Mock()
        machine.process.side_effect = [
            self._process_result(['{"repositories":["cached-repo"]}']),
            self._process_result(['{"name":"cached-repo","tags":["latest"]}']),
            self._process_result(["pull-ok"]),
            self._process_result(["tag-ok"]),
            self._process_result(["push-ok"]),
        ]
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["software"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [
                {
                    "source_ref": "registry.example/cached-repo:latest",
                    "local_name": "cached-repo:latest",
                    "owners": ["software.module:a"],
                    "tier_targets": ["cloud"],
                },
                {
                    "source_ref": "registry.example/missing-repo:latest",
                    "local_name": "missing-repo:latest",
                    "owners": ["software.module:b"],
                    "tier_targets": ["cloud"],
                },
            ],
        }
        image_registry_module.docker_registry(config, [machine])

        commands = [call.args[1] for call in machine.process.call_args_list]
        self.assertIn(["curl", "-fsS", "127.0.0.1:5000/v2/_catalog"], commands)
        self.assertIn(["curl", "-fsS", "127.0.0.1:5000/v2/cached-repo/tags/list"], commands)
        self.assertIn(["docker", "pull", "registry.example/missing-repo:latest"], commands)
        self.assertNotIn(["docker", "pull", "registry.example/cached-repo:latest"], commands)

    def test_docker_registry_mode_missing_pulls_when_required_tag_missing(self):
        machine = mock.Mock()
        machine.process.side_effect = [
            self._process_result(['{"repositories":["cached-repo"]}']),
            self._process_result(['{"name":"cached-repo","tags":["v1"]}']),
            self._process_result(["pull-ok"]),
            self._process_result(["tag-ok"]),
            self._process_result(["push-ok"]),
        ]
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["software"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [
                {
                    "source_ref": "registry.example/cached-repo:latest",
                    "local_name": "cached-repo:latest",
                    "owners": ["software.module:a"],
                    "tier_targets": ["cloud"],
                }
            ],
        }
        image_registry_module.docker_registry(config, [machine])

        commands = [call.args[1] for call in machine.process.call_args_list]
        self.assertIn(["docker", "pull", "registry.example/cached-repo:latest"], commands)

    def test_docker_registry_mode_all_forces_pull(self):
        machine = mock.Mock()
        machine.process.side_effect = [
            self._process_result(['{"repositories":["cached-repo","missing-repo"]}']),
            self._process_result(["pull-a"]),
            self._process_result(["tag-a"]),
            self._process_result(["push-a"]),
            self._process_result(["pull-b"]),
            self._process_result(["tag-b"]),
            self._process_result(["push-b"]),
        ]
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["software"], "registry_refresh": "all"}},
            "prefetch_image_requirements": [
                {
                    "source_ref": "registry.example/cached-repo:latest",
                    "local_name": "cached-repo:latest",
                    "owners": ["software.module:a"],
                    "tier_targets": ["cloud"],
                },
                {
                    "source_ref": "registry.example/missing-repo:latest",
                    "local_name": "missing-repo:latest",
                    "owners": ["software.module:b"],
                    "tier_targets": ["cloud"],
                },
            ],
        }
        image_registry_module.docker_registry(config, [machine])

        commands = [call.args[1] for call in machine.process.call_args_list]
        self.assertIn(["docker", "pull", "registry.example/cached-repo:latest"], commands)
        self.assertIn(["docker", "pull", "registry.example/missing-repo:latest"], commands)

    def test_missing_cached_requirements_reports_unreachable_registry(self):
        machine = mock.Mock()
        machine.process.return_value = self._process_result(
            [],
            ["curl: (7) Failed to connect to 127.0.0.1 port 5000"],
        )
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["software"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [
                {
                    "source_ref": "registry.example/missing-repo:latest",
                    "local_name": "missing-repo:latest",
                    "owners": ["software.module:a"],
                    "tier_targets": ["cloud"],
                },
            ],
        }

        missing = image_registry_module.missing_cached_requirements(config, [machine])

        self.assertEqual(
            [requirement["source_ref"] for requirement in missing],
            ["registry.example/missing-repo:latest"],
        )

    def test_missing_cached_requirements_reports_only_missing_tags(self):
        machine = mock.Mock()
        machine.process.side_effect = [
            self._process_result(['{"repositories":["cached-repo","missing-tag"]}']),
            self._process_result(['{"name":"cached-repo","tags":["latest"]}']),
            self._process_result(['{"name":"missing-tag","tags":["v1"]}']),
        ]
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"run": {"targets": ["software"], "registry_refresh": "missing"}},
            "prefetch_image_requirements": [
                {
                    "source_ref": "registry.example/cached-repo:latest",
                    "local_name": "cached-repo:latest",
                    "owners": ["software.module:a"],
                    "tier_targets": ["cloud"],
                },
                {
                    "source_ref": "registry.example/missing-repo:latest",
                    "local_name": "missing-repo:latest",
                    "owners": ["software.module:b"],
                    "tier_targets": ["cloud"],
                },
                {
                    "source_ref": "registry.example/missing-tag:latest",
                    "local_name": "missing-tag:latest",
                    "owners": ["software.module:c"],
                    "tier_targets": ["cloud"],
                },
            ],
        }

        missing = image_registry_module.missing_cached_requirements(config, [machine])

        self.assertEqual(
            [requirement["source_ref"] for requirement in missing],
            [
                "registry.example/missing-repo:latest",
                "registry.example/missing-tag:latest",
            ],
        )
