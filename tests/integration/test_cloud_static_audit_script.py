"""Protect the offline entry point, source identity and required failure semantics."""

# pylint: disable=missing-function-docstring

import json
import os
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
        syntax = ("audit_syntax", "runner_syntax", "setup_syntax")
        expected = {"compile", "whitespace", "tests", "docs", "suites", *syntax}
        self.assertEqual(set(required), expected)
        for key in syntax:
            self.assertEqual(required[key][1], "-n")
        self.assertEqual(required["docs"], [*audit.PYTHON, "scripts/test/check_docs_paths.py"])
        self.assertTrue((audit.ROOT / required["docs"][-1]).is_file())
        self.assertEqual(required["whitespace"], ["git", "diff", "--check", "HEAD"])

    def test_extended_audit_only_adds_offline_lint_from_selected_python(self):
        self.assertEqual(set(audit.LINT), {"yaml", "ansible"})
        for name, module in (("yaml", "yamllint"), ("ansible", "ansiblelint")):
            self.assertEqual(audit.LINT[name][:4], [*audit.PYTHON, "-m", module])
        self.assertIn("--offline", audit.LINT["ansible"])
        with mock.patch.object(
            Path, "read_text", return_value="ansible-core==1\nansible-lint==1"
        ), mock.patch.object(audit.metadata, "version", return_value="1"), mock.patch.dict(
            os.environ, PATH="/elsewhere/bin"
        ):
            env = audit.lint_environment("ansible")
            self.assertEqual(
                env["PATH"].split(os.pathsep)[0], str(Path(audit.sys.executable).parent)
            )
            self.assertEqual(os.environ["PATH"], "/elsewhere/bin")

    def test_wrong_or_missing_tool_is_reported_without_invoking_it(self):
        for name, result in (
            ("yaml", ["0.0"]),
            ("ansible", [audit.metadata.PackageNotFoundError()]),
        ):
            with self.subTest(name=name), mock.patch.object(
                audit.metadata, "version", side_effect=result
            ), mock.patch.object(subprocess, "run") as run:
                check = audit.run_check(name, audit.LINT[name], required=False)
                run.assert_not_called()
                self.assertNotEqual(check["exit"], 0)
                self.assertIn("requirements-dev.txt", check["output"][0])

    def test_new_audit_records_exact_source_and_failures(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            audit, "ROOT", Path(folder)
        ), mock.patch.object(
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
            self.assertEqual(path.name, f"cloud_static_audit_{result['started_ns']}.json")
            self.assertIsNone(audit.latest_extended(Path(folder)))
            self.assertEqual(result["required"]["docs"]["exit"], 1)
            self.assertEqual(result["python"], audit.sys.executable)
            self.assertEqual(result["revision"], "a" * 40)
            self.assertIsNone(result["final_revision"])
            self.assertEqual(result["informational"], {})
            with mock.patch.object(
                audit, "run_check", side_effect=lambda *a, required: {"exit": int(not required)}
            ), mock.patch.object(audit.sys, "argv", ["audit", "--extended"]):
                self.assertEqual(audit.main(), 0)
            extended, raw = audit.latest_extended(Path(folder))
            latest = json.loads(raw)
            self.assertEqual(extended.name,
                             f"cloud_static_audit_extended_{latest['started_ns']}.json")
            self.assertEqual(set(latest["informational"]), set(audit.LINT))
            self.assertEqual(len(list(reports.iterdir())), 2)
            self.assertEqual(result, json.loads(path.read_bytes()))

    def test_latest_extended_attempt_includes_interruption_before_first_check(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(
            audit, "ROOT", Path(folder)
        ), mock.patch.object(audit, "clean_revision", return_value="b" * 40), mock.patch.object(
            audit.sys, "argv", ["audit", "--extended"]
        ), mock.patch.object(audit.time, "time_ns", return_value=1000):
            directory = Path(folder) / audit.REPORTS
            directory.mkdir(parents=True)
            older = directory / "cloud_static_audit_extended_999.json"
            older.write_bytes(b"earlier")
            with mock.patch.object(audit, "run_check", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    audit.main()
            self.assertEqual(audit.latest_extended(Path(folder)),
                             (directory / "cloud_static_audit_extended_1000.json", b""))
            newer = directory / "cloud_static_audit_extended_1001.json"
            newer.symlink_to(older)
            self.assertIsNone(audit.latest_extended(Path(folder)))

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
