"""QEMU base preload selection and identity checks."""

import copy
import json
import unittest
from unittest import mock

from infrastructure import image_registry as image_registry_module
from infrastructure import machine as machine_module
from infrastructure.machine import Machine
from input.configuration import image_requirements
from modules.benchmarks.text_translation.fixture import PINS
from tests.unit.image_fixtures import none_software_domain

PUBLISHER = PINS["publisher"]


class ImagePrefetchFlowTests(unittest.TestCase):
    """Exercise guest pulls and registry reads without changing a Docker host."""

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

    def _manifest_machine(self, body):
        if body is None:
            body = ""
        elif not isinstance(body, str):
            body = json.dumps(body)
        machine = mock.Mock()
        machine.process.side_effect = [
            self._process_result(["Docker-Content-Digest: sha256:" + "b" * 64]),
            self._process_result(body.splitlines()),
        ]
        return machine

    def _preload(self, machine):
        config = {
            "registry": "127.0.0.1:5000",
            "domains": {"software": none_software_domain()},
            "prefetch_image_requirements": [
                self._digest_requirement(PUBLISHER["source_ref"], "publisher")
            ],
        }
        return image_registry_module.qemu_base_preload_identities(
            config, [machine], "base_endpoint_none_np1_mm0_0_matthijs",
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
                    machine = self._manifest_machine(body)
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

    def test_incomplete_manifests_cannot_identify_a_preload(self):
        """Refuse an invalid image or descriptor even when the response has a digest."""
        valid = self._manifest_payload(PUBLISHER["config_digest"])
        valid["layers"] = [{
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": "sha256:" + "1" * 64, "size": 1,
        }]
        missing = object()

        def reject(payload):
            with self.assertRaisesRegex(RuntimeError, "Cannot verify QEMU base preload identity"):
                self._preload(self._manifest_machine(payload))

        reject(None)
        reject("not-json")
        reject({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": []})
        for key, values in {
            "schemaVersion": (missing, 3, True, 2.0, "2"),
            "config": (missing, []),
            "layers": (missing, None, {}, 1, [None]),
        }.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    payload = dict(valid)
                    if value is missing:
                        del payload[key]
                    else:
                        payload[key] = value
                    reject(payload)

        for part, wrong_family in (
            ("config", "application/vnd.docker.container.image.v1+json"),
            ("layers", "application/vnd.docker.image.rootfs.diff.tar.gzip"),
        ):
            for key, values in {
                "mediaType": (missing, "", " \t", 1, wrong_family, "application/vnd.example.layer"),
                "digest": (missing, "", " \t", 1, "sha256:not-a-digest"),
                "size": (missing, -1, True, 1.0, "1"),
            }.items():
                for value in values:
                    with self.subTest(part=part, key=key, value=value):
                        payload = copy.deepcopy(valid)
                        target = payload["config"] if part == "config" else payload["layers"][0]
                        if value is missing:
                            del target[key]
                        else:
                            target[key] = value
                        reject(payload)

    def test_manifest_descriptor_media_type_families_are_accepted(self):
        """Support OCI and Docker descriptors from the corresponding manifest family."""
        expected_digest = PUBLISHER["config_digest"]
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
                    identity, = self._preload(self._manifest_machine(manifest))
                    self.assertEqual(identity["config_digest"], expected_digest)

    def test_manifest_head_requires_one_valid_content_digest(self):
        """A missing, invalid or ambiguous digest stops before the manifest fetch."""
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
                machine.process.return_value = self._process_result(headers)
                with self.assertRaisesRegex(RuntimeError, "Cannot verify QEMU base preload"):
                    self._preload(machine)
                machine.process.assert_called_once()

    def test_scratch_manifest_keeps_the_pinned_config_identity(self):
        """A layerless image still needs the expected config digest."""
        manifest = self._manifest_payload(PUBLISHER["config_digest"])
        self.assertEqual(manifest["layers"], [])
        identity, = self._preload(self._manifest_machine(manifest))
        self.assertEqual(identity["config_digest"], PUBLISHER["config_digest"])

        with mock.patch.dict(
            image_requirements._LOCAL_IMAGE_CONFIG_DIGEST_BY_SOURCE,
            {PUBLISHER["source_ref"]: "not-a-digest"},
        ):
            with self.assertRaisesRegex(ValueError, "Invalid expected local image-config digest"):
                self._preload(self._manifest_machine(manifest))
