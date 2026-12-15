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

    def test_links_resolve_from_each_guide_and_the_project_entry_points(self):
        """Check relative paths, anchors and fenced examples across nested documents."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            self._write_doc(root, "README.md", "# Start here\n[Guide](guides/topic.md#details)")
            guide = root / "docs/guides/topic.md"
            guide.parent.mkdir()
            guide.write_text(
                '## Details\n[Up](../README.md#start-here)\n<a id="old"></a>\n'
                "[Same](#old)\n```\n[Example](missing.md)\n```",
                encoding="utf-8",
            )
            (root / "AGENTS.md").write_text("[Index](docs/README.md)", encoding="utf-8")
            skill = root / ".codex/skills/example/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("[Guide](../../../docs/guides/topic.md)", encoding="utf-8")
            self.assertEqual(check_docs_paths.find_missing_references(root), [])
            guide.write_text("[Missing](#other)", encoding="utf-8")
            skill.write_text("[Bad](unknown.md)", encoding="utf-8")
            (root / "AGENTS.md").write_text("[Missing](docs/no.md)", encoding="utf-8")
            self.assertCountEqual(
                [issue.reference for issue in check_docs_paths.find_missing_references(root)],
                ["guides/topic.md#details", "#other", "unknown.md", "docs/no.md"],
            )

    def test_nested_guides_check_new_roots(self):
        """Every guide must point to current files."""

        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)

            nested = root / "docs" / "projects"
            nested.mkdir(parents=True)
            name = "example.md"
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
