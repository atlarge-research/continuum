"""YAML file I/O and path resolution helpers."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

import yaml


class _StrictLoader(yaml.SafeLoader):
    """Safe YAML loading with unambiguous string-keyed mappings."""

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("expected a mapping node")
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ValueError("mapping keys must be strings")
            if key in mapping:
                raise ValueError(f"duplicate mapping key {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _validate_source_values(value, active: set, visited: set) -> None:
    if isinstance(value, (dict, list)):
        identity = id(value)
        if identity in active:
            raise ValueError("recursive YAML alias")
        if identity in visited:
            return
        active.add(identity)
        children = value.values() if isinstance(value, dict) else value
        for child in children:
            _validate_source_values(child, active, visited)
        active.remove(identity)
        visited.add(identity)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("numeric values must be finite")
    elif value is not None and type(value) not in (str, int, float, bool):
        raise ValueError(f"unsupported YAML value of type {type(value).__name__}")


def load_yaml_source(path: Path) -> tuple[dict, str]:
    """Return a strict YAML mapping and the digest of the bytes that were parsed."""
    contents = path.read_bytes()
    try:
        data = yaml.load(contents, Loader=_StrictLoader)
        if not isinstance(data, dict):
            raise ValueError("expected a top-level mapping")
        _validate_source_values(data, set(), set())
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from exc
    return data, hashlib.sha256(contents).hexdigest()


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_yaml(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as filep:
        data = yaml.safe_load(filep) or {}
    if not isinstance(data, dict):
        raise ValueError("Expected top-level YAML mapping in %s" % (path))
    return data


def sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as filep:
        while True:
            chunk = filep.read(8192)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def resolve_profile_path(experiment_path: Path, profile_kind: str, ref: str) -> Path:
    """Resolve a profile reference to an existing YAML path."""
    ref_path = Path(ref).expanduser()
    if ref_path.is_absolute() and ref_path.exists():
        return ref_path

    root = repo_root()
    candidates = []
    candidates.append((experiment_path.parent / ref).expanduser())
    candidates.append((experiment_path.parent / ("%s.yaml" % ref)).expanduser())
    candidates.append((experiment_path.parent / ("%s.yml" % ref)).expanduser())
    candidates.append((root / ref).expanduser())
    candidates.append((root / ("%s.yaml" % ref)).expanduser())
    candidates.append((root / ("%s.yml" % ref)).expanduser())
    candidates.append((root / "configs" / "profiles" / profile_kind / ("%s.yaml" % ref)))
    candidates.append(
        (Path.home() / ".continuum" / "configs" / "profiles" / profile_kind / ("%s.yaml" % ref))
    )

    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate

    raise FileNotFoundError("Could not resolve %s profile reference '%s'" % (profile_kind, ref))
