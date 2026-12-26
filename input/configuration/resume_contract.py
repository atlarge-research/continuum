"""Resume fingerprint for the resolved experiment lock."""

import hashlib
import json

HASH_PREFIX = "sha256:"


def hash_resume_contract(details):
    """Return a deterministic hash for resume contract details."""
    if not isinstance(details, dict):
        raise ValueError("Invalid resume contract path resume_contract.details: expected mapping")
    encoded = json.dumps(
        details,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return "%s%s" % (HASH_PREFIX, hashlib.sha256(encoded).hexdigest())
