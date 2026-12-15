#!/usr/bin/env python3
"""Check documentation references to repo-local paths."""

from __future__ import annotations

from dataclasses import dataclass
import re
from pathlib import Path
from typing import Iterable, List

try:
    from scripts.test.check_release_matrix import RETIRED_ROW_REFERENCES
except ModuleNotFoundError:  # Direct script execution.
    from check_release_matrix import RETIRED_ROW_REFERENCES


ROOT = Path(__file__).resolve().parents[2]
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")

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

HISTORICAL_EVIDENCE_ROWS = {
    "release_evidence_qemu_mist_image_2026-06-02.md": "P-QEMU-07",
    "release_evidence_qemu_mist_image_2026-07-08.md": "P-QEMU-07",
    "release_evidence_qemu_mist_software_2026-05-31.md": "P-QEMU-07-SW",
    "release_evidence_qemu_mist_software_2026-06-02.md": "P-QEMU-07-SW",
    "release_evidence_qemu_mist_software_2026-07-08.md": "P-QEMU-07-SW",
    "release_evidence_qemu_openfaas_image_2026-07-08.md": "P-QEMU-10",
    "release_evidence_qemu_openfaas_image_local_2026-06-02.md": "P-QEMU-10-APP-LOCAL",
    "release_evidence_qemu_openfaas_image_local_2026-07-08.md": "P-QEMU-10-APP-LOCAL",
    "release_evidence_qemu_openfaas_software_2026-05-31.md": "P-QEMU-10-SW-LOCAL",
    "release_evidence_qemu_openfaas_software_2026-06-02.md": "P-QEMU-10-SW-LOCAL",
    "release_evidence_qemu_openfaas_software_2026-07-08.md": "P-QEMU-10-SW-LOCAL",
}


def historical_references(doc_name: str) -> set[str]:
    """Return the retired source paths recorded by these frozen release documents."""
    if doc_name == "release_certification_matrix.md":
        return {ref for refs in RETIRED_ROW_REFERENCES.values() for ref in refs}
    row = HISTORICAL_EVIDENCE_ROWS.get(doc_name)
    if row is None:
        return set()
    profile = ("mist-endpoint-runtime.yaml" if row.startswith("P-QEMU-07")
               else "k8s-openfaas.yaml")
    return {*RETIRED_ROW_REFERENCES[row], "configs/profiles/software/" + profile}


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
    if not reference:
        return ""
    if reference.startswith(("http://", "https://", "/", "~")):
        return ""
    if any(char.isspace() for char in reference):
        return ""
    if any(char in reference for char in "<>|*$"):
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


def iter_doc_references(doc_path: Path) -> Iterable[str]:
    """Yield normalized repo-local path references from a Markdown document."""
    text = doc_path.read_text(encoding="utf-8", errors="ignore")
    text = strip_fenced_code_blocks(text)
    for token in INLINE_CODE_RE.findall(text):
        reference = normalize_reference(token)
        if reference:
            yield reference


def find_missing_references(root: Path = ROOT) -> List[MissingReference]:
    """Return missing repo-local path references from Markdown docs under root/docs."""
    root = root.resolve()
    missing = []
    for doc_path in sorted((root / "docs").rglob("*.md")):
        rel_doc = doc_path.relative_to(root).as_posix()
        references = set(iter_doc_references(doc_path)) - historical_references(
            doc_path.relative_to(root / "docs").as_posix()
        )
        for reference in sorted(references):
            if not (root / reference).exists():
                missing.append(MissingReference(rel_doc, reference))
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
