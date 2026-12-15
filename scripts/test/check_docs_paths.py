#!/usr/bin/env python3
"""Check documentation references to repo-local paths."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
import re
from pathlib import Path
from urllib.parse import unquote


ROOT = Path(__file__).resolve().parents[2]
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")

LINK_RE = re.compile(r"\]\(([^\s)]+)\)")
KNOWN_PATH_PREFIXES = (
    "application/",
    "applications/",
    "modules/",
    "projects/",
    "configs/",
    "configuration/",
    "docs/",
    "execution_model/",
    "infrastructure/",
    "input/",
    "playbooks/",
    "resource_manager/",
    "roles/",
    "scripts/",
    "sysconfig/",
    "tests/",
)
KNOWN_ROOT_PATHS = (
    ".ansible-lint",
    "README.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "ansible.cfg",
    "continuum.py",
    "requirements.txt",
)


@dataclass(frozen=True)
class MissingReference:
    """A missing repo-local path reference found in a docs file."""

    doc_path: str
    reference: str


def strip_fenced_code_blocks(text: str) -> str:
    """Remove fenced code blocks before scanning inline-code references."""
    kept_lines = []
    in_fence = False
    fence_marker = ""

    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            continue
        if not in_fence:
            kept_lines.append(line)

    return "\n".join(kept_lines)


def normalize_reference(token: str) -> str:
    """Return a normalized candidate path, or an empty string for non-path tokens."""
    reference = token.strip().strip(".,;)")
    if reference.startswith(("http://", "https://", "/", "~")) or re.search(
        r"[\s<>|*$]", reference
    ):
        return ""

    while reference.startswith("./"):
        reference = reference[2:]

    reference = reference.split("#", 1)[0]
    reference = reference.split(":", 1)[0]
    if not reference or ".." in Path(reference).parts:
        return ""

    if reference.startswith(KNOWN_PATH_PREFIXES) or reference in KNOWN_ROOT_PATHS:
        return reference
    return ""


def find_missing_references(root: Path = ROOT) -> list[MissingReference]:
    """Check root-relative code paths, relative Markdown links and local anchor targets."""
    root = root.resolve()
    missing = []
    docs = [
        root / "AGENTS.md",
        *(root / "docs").rglob("*.md"),
        *(root / ".codex/skills").glob("*/SKILL.md"),
    ]

    @cache
    def anchors(path):
        content = strip_fenced_code_blocks(path.read_text(encoding="utf-8"))
        explicit = set(re.findall(r'<a\s+(?:id|name)=["\x27]([^"\x27]+)', content))
        headings = re.findall(r"^#{1,6}\s+(.+)$", content, re.MULTILINE)
        return explicit | {
            re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in headings
        }

    for doc in sorted(docs):
        if not doc.is_file():
            continue
        rel_doc = doc.relative_to(root).as_posix()
        content = strip_fenced_code_blocks(doc.read_text(encoding="utf-8"))
        paths = {normalize_reference(item) for item in INLINE_CODE_RE.findall(content)}
        for path in sorted(paths):
            if path and not (root / path).exists():
                missing.append(MissingReference(rel_doc, path))
        for link in sorted(set(LINK_RE.findall(INLINE_CODE_RE.sub("", content)))):
            if re.match(r"[a-zA-Z][\w+.-]*:|//", link):
                continue
            path, _, anchor = unquote(link).partition("#")
            target = (doc.parent / path).resolve() if path else doc
            if (
                not target.is_relative_to(root)
                or not target.exists()
                or (anchor and target.suffix == ".md" and anchor not in anchors(target))
            ):
                missing.append(MissingReference(rel_doc, link))
    return missing


def main() -> int:
    """Run the docs path reference check."""
    missing = find_missing_references(ROOT)
    for item in missing:
        print("%s: %s" % (item.doc_path, item.reference))
    print("TOTAL_MISSING_REFERENCES=%d" % (len(missing)))
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
