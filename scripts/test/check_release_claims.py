#!/usr/bin/env python3
"""Flag explicit unsupported statements in guides. Evidence still needs human review."""

from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
CLOUD = r"(?:gcp|google cloud|aws)"
MODULE = r"(?:kubeedge|mist|openfaas)"
APPLICATION = r"(?:application|image[- ]classification|image/build)"
CERTIFIED = r"(?:certified|release[- ]supported)"
# Match specific assertions. A provider and the word "support" on one line prove little.
CLAIMS = {
    "QEMU is a provider module": (
        r"qemu core|core qemu|qemu is (?:part of |inside )?(?:the )?(?:continuum )?core"
        r"|(?:continuum )?core (?:includes|contains) qemu"
    ),
    "intermediate milestone only": (
        r"(?:m1|rework|this (?:branch|release|milestone)) (?:is )?(?:(?:the|a) )?"
        r"(?:(?:full|final) (?:release|replacement (?:for|of) (?:old )?main)"
        r"|fully replaces (?:old )?main)"
    ),
    "cloud support needs cloud-backed proof": (
        rf"(?:supports|certifies|release[- ]supported) {CLOUD}"
        rf"|{CLOUD} (?:is |are )?(?:now |fully )?(?:supported|{CERTIFIED})"
    ),
    "application parity needs current evidence": (
        rf"{MODULE} {APPLICATION} (?:parity )?(?:is )?{CERTIFIED}"
        rf"|(?:certifies|{CERTIFIED}) {MODULE} {APPLICATION}"
    ),
    "only selected QEMU cases have evidence": (
        rf"(?:full |all |complete )?qemu (?:old[- ]main )?parity (?:is )?(?:complete|{CERTIFIED})"
        r"|(?:supports|certifies) (?:full|all|complete) qemu parity"
    ),
    "examples alone do not establish support": (
        r"(?:shipped|all) ya?ml examples are release[- ]supported"
    ),
    "readiness needs explicit runtime proof": (
        r"(?:has|with|provides) (?:explicit edge|gateway) readiness checks"
        r"|retained readiness snapshot (?:showed|confirmed) (?:a )?healthy gateway"
    ),
}


def find_release_claim_issues(root=ROOT):
    """Report concrete assertions with their source location, independent of document layout."""
    for folder in ("docs", "configuration"):
        for path in sorted((root / folder).rglob("*.md")):
            fence = None
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                prefix = line.lstrip()[:3]
                if prefix in ("~~~", "```"):
                    if not fence or fence == prefix:
                        fence = None if fence else prefix
                    continue
                if fence:
                    continue
                prose = re.sub(r"\]\([^)]+\)", "]", line).replace("`", "").replace("**", "")
                for message, pattern in CLAIMS.items():
                    if re.search(rf"\b(?:{pattern})\b", prose, re.IGNORECASE):
                        yield f"{path.relative_to(root)}:{number}: {message}"


if __name__ == "__main__":
    issues = list(find_release_claim_issues())
    for issue in issues:
        print(issue)
    raise SystemExit(int(bool(issues)))
