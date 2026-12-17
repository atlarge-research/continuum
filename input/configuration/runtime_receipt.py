"""Strict JSON reading and private atomic publication for runtime receipts."""

from __future__ import annotations

from collections.abc import Mapping
import json
import math
import os
from pathlib import Path
import tempfile


class ReceiptDurabilityError(OSError):
    """The replacement is visible, but syncing its directory failed."""


def canonical_json(value) -> bytes:
    """Serialize a JSON value deterministically and reject non-finite numbers."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=_mapping_default,
    ).encode()


def _mapping_default(value):
    """Extend standard JSON fallback handling only to generic mappings."""
    if isinstance(value, Mapping):
        return dict(value)
    return json.JSONEncoder().default(value)


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_nonfinite(_value):
    raise ValueError("non-finite JSON number")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        _reject_nonfinite(value)
    return number


def decode_json(raw: str | bytes):
    """Decode a JSON value, rejecting duplicate keys and non-finite numbers."""
    try:
        return json.loads(
            raw, object_pairs_hook=_unique_keys, parse_constant=_reject_nonfinite,
            parse_float=_finite_float,
        )
    except RecursionError as exc:
        raise ValueError("JSON nesting exceeds parser limit") from exc


def read_json_object(path: Path, label: str) -> dict:
    """Read one strict JSON object, with errors attributed to the receipt."""
    try:
        document = decode_json(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path}: invalid {label} JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"{path}: {label} document must be a JSON object")
    return document


def write_private_receipt(path: Path, contents: bytes, label: str) -> None:
    """Replace a receipt atomically and sync the containing directory."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as filep:
            temporary = Path(filep.name)
            os.fchmod(filep.fileno(), 0o600)
            filep.write(contents)
            filep.flush()
            os.fsync(filep.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise ReceiptDurabilityError(
            f"{path}: {label} replaced but directory sync failed: {exc}"
        ) from exc
