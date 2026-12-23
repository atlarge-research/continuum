"""Passive admission of operator-pinned Columbo portable node inputs.

Pins establish input identity; this module makes no runtime or qualification claim.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re

from input.configuration.runtime_receipt import decode_json
from modules.software.kubecontrol import archive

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
    """Pinned source and expected binary identities for one node archive."""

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
    _require(isinstance(value, dict) and set(value) == set(archive.BINARY_ROLES),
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


def _manifest(option, budget):
    option = resolve_option(option)
    manifest = Path(option["manifest"])
    _require(manifest.resolve(strict=True) == manifest, "Canonical artifact path required")
    raw = archive.read_bytes(
        manifest, {"bytes": manifest.stat().st_size, "sha256": option["manifest_sha256"]},
        budget, cap=16 * archive.MIB,
    )
    value = decode_json(raw)
    _require(isinstance(value, dict) and value.get("kind") == "ColumboPortableArtifactInputs"
             and type(value.get("schema_version")) is int and value["schema_version"] == 1
             and value.get("platform") == "linux/amd64", "Invalid portable artifact manifest")
    epoch = value.get("epoch")
    _require(type(epoch) is int and 0 <= epoch <= 0xffffffff, "Invalid artifact epoch")
    _source(value.get("source"), epoch)
    _native(value.get("native_requirements"))
    node = value.get("node_archive")
    _require(isinstance(node, dict) and set(node) == {"bytes", "sha256"}
             and type(node["bytes"]) is int and 0 < node["bytes"] <= 640 * archive.MIB
             and node["sha256"] == option["sha256"], "Node archive pin/size mismatch")
    members = value.get("node_members")
    _require(isinstance(members, dict) and all(isinstance(name, str) for name in members),
             "Invalid node member projection")
    prefix = "kubernetes/node/bin/"
    binaries = {prefix + role for role in archive.NODE_ROLES}
    _require({name for name in members if name.startswith(prefix)} == binaries,
             "Exactly six node binary members required")
    for name in binaries:
        row = members[name]
        _require(isinstance(row, dict) and row.get("kind") == "file"
                 and type(row.get("mode")) is int and row["mode"] == 0o755
                 and type(row.get("bytes")) is int and row["bytes"] > 0
                 and _sha(row.get("sha256")), "Invalid executable node binary member")
    artifact = NodeArtifact(
        Path(option["archive"]), option["sha256"], value["source"],
        {role: members[prefix + role]["sha256"] for role in archive.NODE_ROLES},
        value["native_requirements"],
    )
    return artifact, value


def read_node_manifest(option):
    """Read pinned expectations for checks against installed binaries."""
    budget = archive.Budget()
    artifact, value = _manifest(option, budget)
    archive.check_manifest(value["node_members"], file_cap=320 * archive.MIB)
    budget.check(terminal=True)
    return artifact


def verify_node_artifact(option, budget=None):
    """Verify the complete installation archive before building or reusing a base."""
    budget = budget or archive.Budget()
    artifact, value = _manifest(option, budget)
    path = artifact.archive
    _require(path.resolve(strict=True) == path, "Canonical artifact path required")
    _require(path.stat().st_size == value["node_archive"]["bytes"],
             "Node archive pin/size mismatch")
    archive.verify_archive(path, value["node_members"], value["epoch"], budget, artifact.sha256)
    budget.check(terminal=True)
    return artifact
