"""Unit tests for the docs path reference checker."""

import tempfile
import unittest
from pathlib import Path

from scripts.test import check_docs_paths


class CheckDocsPathsTests(unittest.TestCase):
    def _write_doc(self, root: Path, name: str, text: str):
        docs = root / "docs"
        docs.mkdir(parents=True, exist_ok=True)
        (docs / name).write_text(text, encoding="utf-8")

    def test_existing_repo_shaped_reference_passes(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "configs").mkdir()
            (root / "configs" / "example.yaml").write_text("kind: test\n", encoding="utf-8")
            self._write_doc(root, "guide.md", "Use `configs/example.yaml`.")

            self.assertEqual(check_docs_paths.find_missing_references(root), [])

    def test_missing_repo_shaped_reference_is_reported(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_doc(root, "guide.md", "Use `configs/missing.yaml`.")

            self.assertEqual(
                check_docs_paths.find_missing_references(root),
                [check_docs_paths.MissingReference("docs/guide.md", "configs/missing.yaml")],
            )

    def test_bare_names_are_ignored(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_doc(
                root,
                "guide.md",
                "Ignore `.yaml`, `metadata.json`, and `runtime_config.py`.",
            )

            self.assertEqual(check_docs_paths.find_missing_references(root), [])

    def test_retired_path_is_allowed_only_in_matching_historical_documents(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            retired = "configs/profiles/software/k8s-openfaas.yaml"
            historical = "release_evidence_qemu_openfaas_image_2026-07-08.md"
            self._write_doc(root, historical, f"Profile `{retired}`.")
            self._write_doc(root, "guide.md", f"Use `{retired}`.")

            self.assertEqual(
                check_docs_paths.find_missing_references(root),
                [check_docs_paths.MissingReference("docs/guide.md", retired)],
            )

    def test_nested_guides_check_new_roots_without_inheriting_evidence_exceptions(self):
        """Retired path exceptions apply only to the original evidence file."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            nested = root / "docs" / "projects"
            nested.mkdir(parents=True)
            name = "release_evidence_qemu_openfaas_image_2026-07-08.md"
            paths = [
                "applications/missing.py",
                "configs/profiles/software/k8s-openfaas.yaml",
                "modules/missing.py",
                "projects/missing.yaml",
            ]
            (nested / name).write_text(" ".join(f"`{p}`" for p in paths), encoding="utf-8")
            self.assertEqual(
                check_docs_paths.find_missing_references(root),
                [check_docs_paths.MissingReference(f"docs/projects/{name}", p) for p in paths],
            )

    def test_existing_test_layout_paths_are_allowed(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "tests" / "unit").mkdir(parents=True)
            (root / "tests" / "integration").mkdir(parents=True)
            self._write_doc(
                root,
                "guide.md",
                "Test layout has `tests/unit/` and `tests/integration/`.",
            )

            self.assertEqual(check_docs_paths.find_missing_references(root), [])

            self._write_doc(root, "missing.md", "Missing `tests/unit/test_absent.py`.")
            self.assertEqual(
                check_docs_paths.find_missing_references(root),
                [check_docs_paths.MissingReference("docs/missing.md", "tests/unit/test_absent.py")],
            )

    def test_fenced_code_blocks_are_not_scanned(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_doc(
                root,
                "guide.md",
                "```text\n`configs/generated.yaml`\n```\n",
            )

            self.assertEqual(check_docs_paths.find_missing_references(root), [])

    def test_line_and_anchor_suffixes_resolve_to_existing_path(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "input").mkdir()
            (root / "input" / "input.py").write_text("# test\n", encoding="utf-8")
            self._write_doc(
                root,
                "guide.md",
                "See `input/input.py:12` and `input/input.py#details`.",
            )

            self.assertEqual(check_docs_paths.find_missing_references(root), [])


if __name__ == "__main__":
    unittest.main()
