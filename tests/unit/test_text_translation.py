"""Focused unit tests for text-translation application contracts."""

import unittest

from input.configuration.image_requirements import (
    ImageDeclaration, expected_local_config_digest, verified_image_ref,
)
from modules.benchmarks.text_translation.fixture import PINS


class TextTranslationImageSelectionTests(unittest.TestCase):
    """Validate immutable sources and source-independent run-local names."""

    def test_translation_pins_keep_index_manifest_and_config_distinct(self):
        """Both published indexes must resolve to the trusted amd64 leaf and config."""
        pins = {
            "publisher": (
                "sha256:502142b93182c63f1225165f44d0308537aac95ee75a99b6f0ba19e668f6f6bf",
                "sha256:131c660632302a286541d4d7c1e5e313751eae0d260a59d7929899af3c0a010f",
                "sha256:5fab1472b1ba67c56b86dcb48c7d9aeee270604a42514f0edf6f853988f57cfe",
            ),
            "subscriber": (
                "sha256:9aac61a0a1f0fe8938db7283b7f09ab9f9c5f84d95467fa267e9ca3220aabd26",
                "sha256:183227758afcf34482871ef704ffc6c26d2a3f616bab2b9cd2b9f8618f41d821",
                "sha256:8973a8d27ba02c08b5dbbc43329a1c8f54c56a887945e3520cc10bab63167417",
            ),
        }
        owner = "benchmark.stage:translation"
        for role, (index, leaf, config) in pins.items():
            with self.subTest(role=role):
                source = f"redplanet00/continuum-text-translation-{role}@{index}"
                self.assertEqual(PINS[role], {"source_ref": source, "config_digest": config})
                alias = f"text_translation_{role}_en-nl-8aad73b-r1"
                image = ImageDeclaration(owner, role, source, alias, (1,), "linux/amd64")
                self.assertEqual(image.source_digest, index)
                self.assertEqual(image.source_manifest_digest, leaf)
                self.assertEqual(image.expected_config_digest, config)
                self.assertEqual(expected_local_config_digest(source), config)

                prefix = f"local:5000/{alias}@"
                verified = verified_image_ref(
                    [image], {alias: prefix + leaf}, "local:5000", owner, role,
                )
                self.assertEqual(verified, prefix + leaf)
                with self.assertRaisesRegex(ValueError, "Unexpected verified image digest"):
                    verified_image_ref([image], {alias: prefix + index}, "local:5000", owner, role)
                with self.assertRaisesRegex(ValueError, "Translation"):
                    ImageDeclaration(owner, role, source, alias, (1,), "linux/arm64")


if __name__ == "__main__":
    unittest.main()
