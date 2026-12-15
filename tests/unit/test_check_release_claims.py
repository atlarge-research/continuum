"""The wording check flags specific overclaims without prescribing a documentation structure."""

from pathlib import Path
import tempfile
import unittest

from scripts.test.check_release_claims import find_release_claim_issues


class ReleaseClaimTests(unittest.TestCase):
    """Check current support claims separately from plans and history."""

    def test_explicit_claims_even_with_caveats(self):
        """Neither an old row ID nor a restriction renews runtime support."""
        claims = [
            "The QEMU core is ready.",
            "QEMU is part of the Continuum core.",
            "The rework is a full replacement for main.",
            "Continuum M1 is the final release for the rework.",
            "Continuum supports GCP/AWS in this release.",
            "Continuum supports AWS in this release, given credentials.",
            "Google Cloud is release-supported.",
            "KubeEdge application parity is certified only for `P-QEMU-06`.",
            "Mist application parity is certified but requires a registry cache.",
            "Full QEMU parity is certified.",
            "All shipped YAML examples are release-supported.",
            "`openfaas` has VM-backed evidence with gateway readiness checks.",
            "The retained readiness snapshot showed a healthy gateway.",
        ]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for area in ("docs/guides", "configuration/nested"):
                path = root / area / "example.md"
                path.parent.mkdir(parents=True)
                path.write_text("\n".join(claims), encoding="utf-8")
                found = list(find_release_claim_issues(root))
                for i, claim in enumerate(claims, 1):
                    with self.subTest(claim=claim, area=area):
                        self.assertTrue(any(f"{area}/example.md:{i}:" in msg for msg in found))

    def test_plans_negation_and_examples(self):
        """Do not mandate back-links, scan commands, or treat a requirement as a result."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "docs").mkdir()
            (root / "docs/guide.md").write_text(
                "QEMU is not part of the Continuum core.\n"
                "M1 is an intermediate milestone. M1 is not a final release.\n"
                "AWS rows require evidence before they can be release-supported.\n"
                "Google Cloud is not certified. Do not claim full QEMU parity.\n"
                "This evidence does not certify OpenFaaS gateway readiness.\n"
                "Selected QEMU cases passed on the recorded source.\n"
                "```sh\necho 'Continuum supports AWS'\n```\n",
                encoding="utf-8",
            )
            self.assertEqual(list(find_release_claim_issues(root)), [])
