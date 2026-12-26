"""Focused unit tests for text-translation application contracts."""

import unittest

from input.configuration import image_requirements


class TextTranslationImageSelectionTests(unittest.TestCase):
    """Validate immutable sources and source-independent run-local names."""

    def test_typed_translation_pin_keeps_index_platform_and_config_distinct(self):
        """The translation index is explicitly tied to its trusted amd64 leaf and config."""
        source = (
            "redplanet00/continuum-text-translation-publisher"
            "@sha256:502142b93182c63f1225165f44d0308537aac95ee75a99b6f0ba19e668f6f6bf"
        )
        declaration = image_requirements.ImageDeclaration(
            "benchmark.stage:translation", "endpoint", source,
            "text_translation_publisher_en-nl-8aad73b-r1", (1,), "linux/amd64",
        )
        self.assertNotEqual(declaration.source_digest, declaration.source_manifest_digest)
        self.assertEqual(
            declaration.source_manifest_digest,
            "sha256:131c660632302a286541d4d7c1e5e313751eae0d260a59d7929899af3c0a010f",
        )
        self.assertEqual(
            declaration.expected_config_digest,
            "sha256:5fab1472b1ba67c56b86dcb48c7d9aeee270604a42514f0edf6f853988f57cfe",
        )
        prefix = f"local:5000/{declaration.local_name}@"
        expected = prefix + declaration.source_manifest_digest
        self.assertEqual(
            image_requirements.verified_image_ref(
                (declaration,), {declaration.local_name: expected},
                "local:5000", declaration.owner, declaration.role,
            ),
            expected,
        )
        with self.assertRaisesRegex(ValueError, "Unexpected verified image digest"):
            image_requirements.verified_image_ref(
                (declaration,), {declaration.local_name: prefix + declaration.source_digest},
                "local:5000", declaration.owner, declaration.role,
            )
        with self.assertRaisesRegex(ValueError, "Translation"):
            image_requirements.ImageDeclaration(
                "benchmark.stage:translation", "endpoint", source,
                declaration.local_name, (1,), "linux/arm64",
            )

    def test_catalog_pins_published_images_by_oci_index_digest(self):
        """The maintained images are selected only by their published OCI digests."""
        source_refs = image_requirements._resolve_catalog_sources(  # pylint: disable=protected-access
            "app.text_translation",
            "benchmark.stage:text-translation",
        )

        self.assertEqual(
            set(source_refs),
            {
                "redplanet00/continuum-text-translation-publisher"
                "@sha256:502142b93182c63f1225165f44d0308537aac95ee75a99b6f0ba19e668f6f6bf",
                "redplanet00/continuum-text-translation-subscriber"
                "@sha256:9aac61a0a1f0fe8938db7283b7f09ab9f9c5f84d95467fa267e9ca3220aabd26",
            },
        )
        for source_ref in source_refs:
            self.assertNotIn(":en-nl-8aad73b-r1", source_ref)
            self.assertRegex(source_ref, r"@sha256:[0-9a-f]{64}$")

        expected_config_digests = {
            (
                "redplanet00/continuum-text-translation-publisher"
                "@sha256:502142b93182c63f1225165f44d0308537aac95ee75a99b6f0ba19e668f6f6bf"
            ): "sha256:5fab1472b1ba67c56b86dcb48c7d9aeee270604a42514f0edf6f853988f57cfe",
            (
                "redplanet00/continuum-text-translation-subscriber"
                "@sha256:9aac61a0a1f0fe8938db7283b7f09ab9f9c5f84d95467fa267e9ca3220aabd26"
            ): "sha256:8973a8d27ba02c08b5dbbc43329a1c8f54c56a887945e3520cc10bab63167417",
        }
        self.assertEqual(
            {
                source_ref: image_requirements.expected_local_config_digest(source_ref)
                for source_ref in source_refs
            },
            expected_config_digests,
        )

    def test_runtime_image_ref_preserves_unpinned_legacy_reference_exactly(self):
        config = {"registry": "registry.local:5000"}
        legacy_ref = "registry.local:5000/repository/image:tag"

        self.assertEqual(
            image_requirements.runtime_image_ref(config, legacy_ref),
            legacy_ref,
        )

    def test_runtime_image_ref_requires_verified_mapping_for_pinned_alias(self):
        local_name = "text_translation_subscriber_en-nl-8aad73b-r1"
        legacy_ref = "registry.local:5000/%s" % (local_name,)
        config = {"registry": "registry.local:5000"}

        with self.assertRaisesRegex(ValueError, "Missing verified immutable"):
            image_requirements.runtime_image_ref(config, legacy_ref)

        config["verified_runtime_image_refs"] = {
            local_name: "other-registry:5000/%s@sha256:%s" % (local_name, "a" * 64)
        }
        with self.assertRaisesRegex(ValueError, "Invalid verified immutable"):
            image_requirements.runtime_image_ref(config, legacy_ref)

    def test_runtime_image_ref_returns_verified_active_registry_digest(self):
        local_name = "text_translation_subscriber_en-nl-8aad73b-r1"
        legacy_ref = "registry.local:5000/%s" % (local_name,)
        immutable_ref = "%s@sha256:%s" % (legacy_ref, "a" * 64)
        config = {
            "registry": "registry.local:5000",
            "verified_runtime_image_refs": {local_name: immutable_ref},
        }

        self.assertEqual(
            image_requirements.runtime_image_ref(config, legacy_ref),
            immutable_ref,
        )


if __name__ == "__main__":
    unittest.main()
