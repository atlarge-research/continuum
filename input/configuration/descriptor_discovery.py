"""Discover configuration contracts in trusted Continuum module packages."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import re
import sys
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Literal, Mapping, Tuple

from . import validation_utils, yaml_io
from .image_requirements import _validate_image_name, is_valid_sha256_digest

if TYPE_CHECKING:
    from resource_manager.owned_plan import Action, OwnedAction

    from .image_requirements import ImageDeclaration
    from .resolved_experiment import ModuleSelection, ProviderSelection, Resource


class ModuleKind(Enum):
    """Trusted descriptor directories and module kinds."""

    INFRASTRUCTURE = "infrastructure"
    SOFTWARE = "software"
    BENCHMARK = "benchmarks"


@dataclass(frozen=True)
class CapabilityRequirement:
    """A capability required from explicitly selected providers."""

    capability: str
    scope: Literal["assignment", "experiment", "participants"] = "assignment"
    match: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        if self.scope not in {"assignment", "experiment", "participants"}:
            raise ValueError(f"invalid capability requirement scope {self.scope!r}")
        if bool(self.match) != (self.scope == "participants"):
            raise ValueError("only participant requirements carry a match selector")


OptionResolver = Callable[[dict, Path, str], Mapping[str, object]]
PlacementTags = Callable[
    [Tuple["Resource", ...], Mapping[str, object]], Mapping[int, Mapping[str, str]]
]
PlanActions = Callable[
    ["ModuleSelection | ProviderSelection", Tuple["Resource", ...]], Tuple["Action", ...]
]
PlanImages = Callable[
    ["ModuleSelection", str, Tuple["Resource", ...], Tuple["OwnedAction", ...]],
    Tuple["ImageDeclaration", ...],
]


def resolve_image_pins(value, path: Path, key: str, roles: set[str]) -> dict:
    """Validate an explicit, complete set of immutable role pins from module options."""
    if not isinstance(value, dict) or set(value) != roles:
        expected = ", ".join(sorted(roles))
        validation_utils.fail(path, key, f"expected exactly these roles: {expected}")
    result = {}
    for role in sorted(roles):
        pin = value[role]
        role_key = f"{key}.{role}"
        if not isinstance(pin, dict) or set(pin) != {"source_ref", "config_digest"}:
            validation_utils.fail(path, role_key, "expected source_ref and config_digest")
        source = pin["source_ref"]
        try:
            digest = _validate_image_name(source, local=False)
        except ValueError as exc:
            raise ValueError(f"{path}: {role_key}.source_ref: {exc}") from exc
        if digest is None:
            validation_utils.fail(path, f"{role_key}.source_ref", "expected a SHA-256 source pin")
        if not is_valid_sha256_digest(pin["config_digest"]):
            validation_utils.fail(path, f"{role_key}.config_digest", "expected a SHA-256 digest")
        result[role] = {"source_ref": source, "config_digest": pin["config_digest"]}
    return result


def _no_options(options: dict, path: Path, key: str) -> dict:
    validation_utils.fail_unknown_keys(path, key, options, set())
    return {}


@dataclass(frozen=True)
class ModuleDescriptor:
    """Configuration and placement rules for an installed module."""

    kind: ModuleKind
    name: str
    software_role: Literal["orchestrator", "addon"] | None = None
    provides: tuple[str, ...] = ()
    requires: tuple[CapabilityRequirement, ...] = ()
    resolve_options: OptionResolver = field(default=_no_options, compare=False, repr=False)
    placement_tags: PlacementTags | None = field(default=None, compare=False, repr=False)
    plan_actions: PlanActions | None = field(default=None, compare=False, repr=False)
    plan_images: PlanImages | None = field(default=None, compare=False, repr=False)
    _origin: Path | None = field(default=None, init=False, compare=False, repr=False)

    def __post_init__(self):
        if not isinstance(self.kind, ModuleKind):
            raise ValueError(f"invalid descriptor kind {self.kind!r}")
        if not isinstance(self.name, str) or not re.fullmatch("[a-z][a-z0-9_]*", self.name):
            raise ValueError(f"invalid descriptor name {self.name!r}")
        if self.kind == ModuleKind.SOFTWARE:
            if self.software_role not in {"orchestrator", "addon"}:
                raise ValueError(
                    f"software module {self.name!r} requires an orchestrator/addon role"
                )
        elif self.software_role is not None or self.placement_tags is not None:
            raise ValueError(f"invalid software-only settings for module {self.name!r}")
        if self.kind == ModuleKind.INFRASTRUCTURE and self.plan_images is not None:
            raise ValueError(f"infrastructure module {self.name!r} cannot declare workload images")
        capabilities = {requirement.capability for requirement in self.requires}
        if len(capabilities) != len(self.requires):
            raise ValueError(f"duplicate requirement capability for module {self.name!r}")
        optional_callbacks = (self.placement_tags, self.plan_actions, self.plan_images)
        if not callable(self.resolve_options) or any(
            callback is not None and not callable(callback) for callback in optional_callbacks
        ):
            raise ValueError(f"invalid descriptor callback for module {self.name!r}")


DescriptorRegistry = Mapping[Tuple[ModuleKind, str], ModuleDescriptor]


def _load_descriptor(path: Path, kind: ModuleKind) -> ModuleDescriptor:
    name = f"modules.{kind.value}.{path.parent.name}.descriptor"
    spec = spec_from_file_location(name, path)
    if spec is None or spec.loader is None or spec.origin != str(path):
        raise ValueError(f"{path}: could not load trusted module descriptor")
    module = module_from_spec(spec)
    missing = object()
    previous = sys.modules.get(name, missing)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous is missing:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
    descriptor = getattr(module, "DESCRIPTOR", None)
    if not isinstance(descriptor, ModuleDescriptor) or descriptor.kind != kind:
        raise ValueError(f"{path}: expected a {kind.name.lower()} ModuleDescriptor")
    descriptor = replace(descriptor)
    object.__setattr__(descriptor, "_origin", path.absolute())
    return descriptor


def discover_modules(root: Path | None = None) -> DescriptorRegistry:
    """Load descriptors from the repository's module roots in stable path order."""
    root = root if root is not None else yaml_io.repo_root() / "modules"
    if root.is_symlink():
        raise ValueError(f"{root}: module root is a symlink")
    root = root.resolve()
    registry = {}
    for kind in ModuleKind:
        directory = root / kind.value
        if directory.is_symlink():
            raise ValueError(f"{directory}: module kind directory is a symlink")
        if not directory.is_dir():
            continue
        for package in sorted(directory.iterdir()):
            if package.name.startswith("_") or not package.name.isidentifier():
                continue
            if package.is_symlink():
                raise ValueError(f"{package}: module directory is a symlink")
            path = package / "descriptor.py"
            if path.is_symlink():
                raise ValueError(f"{path}: module descriptor is a symlink")
            if not path.is_file():
                continue
            descriptor = _load_descriptor(path, kind)
            key = kind, descriptor.name
            if key in registry:
                raise ValueError(
                    f"{path}: duplicate {kind.name.lower()} module {descriptor.name!r}"
                )
            registry[key] = descriptor
    return MappingProxyType(registry)
