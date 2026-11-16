"""Passive admission of operator-pinned Columbo portable node inputs.

Pins establish input identity; this module makes no runtime or qualification claim.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re

from projects.columbo import artifacts

# Exact integers exclude booleans from the JSON numeric fields.
# pylint: disable=unidiomatic-typecheck


def _require(value, message):
    if not value:
        raise ValueError(message)


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def resolve_option(value):
    """Validate the closed locator without reading files or resolving symlinks."""
    _require(isinstance(value, Mapping)
             and set(value) == {"archive", "sha256", "manifest", "manifest_sha256"},
             "node_artifact requires archive, sha256, manifest and manifest_sha256")
    for key in ("archive", "manifest"):
        name = value[key]
        _require(isinstance(name, str) and name.startswith("/") and not name.startswith("//")
                 and name == str(PurePosixPath(name)) and ".." not in PurePosixPath(name).parts
                 and not any(ord(char) < 32 for char in name) and name != "/",
                 f"{key} requires a canonical absolute file path")
    for key in ("sha256", "manifest_sha256"):
        _require(_sha(value[key]), f"{key} requires a lowercase SHA-256 hex pin")
    return dict(value)


@dataclass(frozen=True)
class NodeArtifact:
    """Verified archive identity and the inputs needed by the software lifecycle."""

    archive: Path
    sha256: str
    source: dict
    member_hashes: dict[str, str]
    native_requirements: dict


def _source(value, epoch):
    _require(isinstance(value, dict), "Missing source projection")
    _require(isinstance(value.get("commit"), str)
             and re.fullmatch(r"[0-9a-f]{40}", value["commit"]) is not None
             and _sha(value.get("patch_sha256")), "Invalid source pins")
    _require(value.get("epoch") == str(epoch) and value.get("patched_equal_after") is True
             and isinstance(value.get("version"), str) and value["version"].strip(),
             "Invalid source version/epoch/final equality")
    for key in ("source_notices", "Go_notices"):
        _require(type(value.get(key)) is int and 0 < value[key] <= 35000,
                 "Invalid source notice projection")


def _native(value):
    _require(isinstance(value, dict) and set(value) == set(artifacts.BINARY_ROLES),
             "Exactly nine native requirement entries required")
    for row in value.values():
        _require(isinstance(row, dict) and set(row) == {"CGO_ENABLED", "ELF_needed_lines"}
                 and row["CGO_ENABLED"] in ("0", "1")
                 and isinstance(row["ELF_needed_lines"], list)
                 and len(row["ELF_needed_lines"]) <= 128,
                 "Invalid native requirements")
        _require(all(isinstance(line, str) and line and len(line) <= 4096
                     and "\0" not in line for line in row["ELF_needed_lines"]),
                 "Invalid native requirement lines")
        _require(row["CGO_ENABLED"] != "0" or not row["ELF_needed_lines"],
                 "Static binary has dynamic requirements")


def verify_node_artifact(option, budget=None):
    """Read bounded pinned metadata and verify the exact canonical node archive."""
    option = resolve_option(option)
    budget = budget or artifacts.Budget()
    archive, manifest = Path(option["archive"]), Path(option["manifest"])
    for path in (archive, manifest):
        _require(path.resolve(strict=True) == path, "Canonical artifact path required")
    # Reuse the packaging reader for no-follow, bounded, hash and change checks.
    raw = artifacts._bytes(  # pylint: disable=protected-access
        manifest, {"bytes": manifest.stat().st_size, "sha256": option["manifest_sha256"]},
        budget, cap=16 * artifacts.MIB,
    )
    value = artifacts._json(raw)  # pylint: disable=protected-access
    _require(isinstance(value, dict) and value.get("kind") == "ColumboPortableArtifactInputs"
             and type(value.get("schema_version")) is int and value["schema_version"] == 1
             and value.get("platform") == "linux/amd64", "Invalid portable artifact manifest")
    epoch = value.get("epoch")
    _require(type(epoch) is int and 0 <= epoch <= 0xffffffff, "Invalid artifact epoch")
    _source(value.get("source"), epoch)
    _native(value.get("native_requirements"))
    node = value.get("node_archive")
    _require(isinstance(node, dict) and set(node) == {"bytes", "sha256"}
             and type(node["bytes"]) is int and 0 < node["bytes"] <= 640 * artifacts.MIB
             and node["sha256"] == option["sha256"]
             and archive.stat().st_size == node["bytes"], "Node archive pin/size mismatch")
    members = value.get("node_members")
    _require(isinstance(members, dict) and all(isinstance(name, str) for name in members),
             "Invalid node member projection")
    prefix = "kubernetes/node/bin/"
    binaries = {prefix + role for role in artifacts.NODE_ROLES}
    _require({name for name in members if name.startswith(prefix)} == binaries,
             "Exactly six node binary members required")
    for name in binaries:
        row = members[name]
        _require(isinstance(row, dict) and row.get("kind") == "file"
                 and type(row.get("mode")) is int and row["mode"] == 0o755
                 and type(row.get("bytes")) is int and row["bytes"] > 0
                 and _sha(row.get("sha256")), "Invalid executable node binary member")
    artifacts.verify_archive(archive, members, epoch, budget, option["sha256"])
    budget.check(terminal=True)
    return NodeArtifact(archive, option["sha256"], value["source"],
                        {role: members[prefix + role]["sha256"] for role in artifacts.NODE_ROLES},
                        value["native_requirements"])
