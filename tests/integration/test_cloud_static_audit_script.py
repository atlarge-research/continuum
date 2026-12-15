"""Protect the offline entry point, source identity and required failure semantics."""

# pylint: disable=missing-function-docstring

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts.test import static_audit as audit


class CloudStaticAuditTests(unittest.TestCase):
    """The audit reads source and local diagnostics only."""

    def test_offline_checks(self):
        required = audit.REQUIRED
        self.assertEqual(len([cmd for cmd in required.values() if "discover" in cmd]), 1)
        self.assertEqual(required["tests"][-6:], ["unittest", "discover", "-s", "tests", "-t", "."])
        self.assertEqual(required["suites"][-1], "--list-suites")
        for key in ("audit_syntax", "runner_syntax", "setup_syntax"):
            self.assertEqual(required[key][1], "-n")
        for key in ("docs", "claims", "matrix"):
            self.assertTrue((audit.ROOT / required[key][-1]).is_file())
        self.assertEqual(required["whitespace"], ["git", "diff", "--check", "HEAD"])

    def test_extra_checks_are_read_only_prerequisites(self):
        suites = json.loads((audit.ROOT / "scripts/test/test_config.json").read_bytes())[
            "test_suites"
        ]
        checks = audit.extra_checks(audit.ROOT)
        for suite in suites.keys() - {"full"}:
            command = checks[suite]
            self.assertIn(suite, command)
            self.assertTrue("--check-only" in command or "--check-prereqs" in command)
            self.assertNotIn("scripts/test/run_smoke_host.sh", command)

    def test_configured_probes_cannot_prime_or_run_during_offline_audit(self):
        helper = "scripts/test/prime_local_registry_cache.py"
        probes = [{"command": ["python3", helper, "--suite", "example"]}]
        suites = {"example": {"prerequisites": {"checks": probes}}}
        with mock.patch.object(
            Path, "read_bytes", return_value=json.dumps({"test_suites": suites})
        ):
            self.assertEqual(
                audit.extra_checks(audit.ROOT)["example"],
                audit.PYTHON + [helper, "--check-only", "--suite", "example"],
            )

    def test_new_audit_records_exact_source_and_failures(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            audit, "ROOT", Path(folder)
        ), mock.patch.object(audit, "extra_checks", return_value={"lint": []}), mock.patch.object(
            audit, "clean_revision", side_effect=["a" * 40, None, "b" * 40, "b" * 40]
        ):

            def failed(name, _command, *, required):
                return {"exit": int(name == "docs" or not required)}

            with mock.patch.object(audit, "run_check", side_effect=failed), mock.patch.object(
                audit.sys, "argv", ["audit"]
            ):
                self.assertEqual(audit.main(), 1)
            reports = Path(folder) / audit.REPORTS
            (path,) = reports.iterdir()
            result = json.loads(path.read_bytes())
            self.assertEqual(result["required"]["docs"]["exit"], 1)
            self.assertEqual(result["python"], audit.sys.executable)
            self.assertEqual(result["revision"], "a" * 40)
            self.assertIsNone(result["final_revision"])
            self.assertEqual(result["informational"], {})
            with mock.patch.object(
                audit, "run_check", side_effect=lambda *a, required: {"exit": int(not required)}
            ), mock.patch.object(audit.sys, "argv", ["audit", "--extended"]):
                self.assertEqual(audit.main(), 0)
            self.assertEqual(len(list(reports.iterdir())), 2)
            self.assertEqual(result, json.loads(path.read_bytes()))

    def test_clean_revision_requires_repository_root_and_no_local_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

            git("init", "-q")
            git(
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "fixture",
            )
            self.assertEqual(audit.clean_revision(root), git("rev-parse", "HEAD"))
            sub = root / "export"
            sub.mkdir()
            self.assertIsNone(audit.clean_revision(sub))
            (sub / "change").touch()
            self.assertIsNone(audit.clean_revision(root))
            git("add", "export")
            self.assertIsNone(audit.clean_revision(root))
            with mock.patch.object(subprocess, "check_output", side_effect=FileNotFoundError):
                self.assertIsNone(audit.clean_revision(root))
