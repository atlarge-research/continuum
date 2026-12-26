"""Run-domain schema validation helpers."""

from __future__ import annotations

from pathlib import Path

from . import validation_utils

_fail = validation_utils.fail


def normalize_targets(
    targets: list,
    path: Path,
    prefix: str,
    allowed_targets: set[str],
) -> list[str]:
    normalized = []
    seen = set()
    for index, target in enumerate(targets):
        key_path = "%s.targets[%s]" % (prefix, index)
        if not isinstance(target, str):
            _fail(path, key_path, "must be a string")
        target = target.strip()
        if target not in allowed_targets:
            _fail(
                path,
                key_path,
                "unsupported run target '%s' (allowed: %s)"
                % (target, ", ".join(sorted(allowed_targets))),
            )
        if target in seen:
            _fail(path, key_path, "duplicate run target '%s'" % (target))
        seen.add(target)
        normalized.append(target)
    return normalized
