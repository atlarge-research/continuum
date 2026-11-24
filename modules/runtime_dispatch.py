"""Admit selected installed benchmark runtimes after pure lock preparation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path, PurePosixPath
import re
import sys
from typing import TYPE_CHECKING, Callable
from types import MappingProxyType

from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.validation_utils import is_int
from resource_manager.owned_plan import PlaybookAction

if TYPE_CHECKING:
    from input.configuration.resolved_lock import PreparedLock
    from input.configuration.resolved_experiment import ModuleSelection, Resource
    from input.configuration.image_requirements import ImageDeclaration
    from infrastructure.ansible import AnsibleRunner
    from infrastructure.qemu.qemu import BaseRecipe
    from infrastructure.pinned_image_registry import StagedImage
    from infrastructure.pinned_image_registry import PreparedImageBatch
    from infrastructure.registry_forwarding import RegistryForwards
    from modules.infrastructure.qemu.deployment_state import GuestBinding
    from modules.infrastructure.qemu.deployment_state import DeploymentState
    from resource_manager.owned_plan import OwnedAction
    from modules.benchmarks.execution import BenchmarkExecution


@dataclass(frozen=True)
class BenchmarkRuntime:
    """A module's pure preflight and existing run/finalize adapters.

    Preflight checks only the already prepared configuration and plan. Guest,
    image transport and workload effects belong to the runtime entry point.
    """

    procedure_id: str
    preflight: Callable[["PreparedLock"], None]
    run_benchmark: Callable[..., "BenchmarkExecution"]
    finalize_result: Callable[..., Path]

    def __post_init__(self):
        if not isinstance(self.procedure_id, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]*", self.procedure_id,
        ):
            raise ValueError("Invalid benchmark runtime procedure ID")
        if not all(callable(callback) for callback in
                   (self.preflight, self.run_benchmark, self.finalize_result)):
            raise ValueError("Invalid benchmark runtime callback")


@dataclass(frozen=True)
class SoftwareContext:
    """One owner's action targets, full assigned read bindings and private preparation scope."""

    selection: ModuleSelection
    actions: tuple[OwnedAction, ...]
    targets: tuple[tuple[Resource, GuestBinding], ...]
    runner: AnsibleRunner
    ssh_key: Path
    known_hosts: Path
    scratch: Path
    images: tuple[ImageDeclaration, ...]
    staged_images: tuple[StagedImage, ...]
    forwards: RegistryForwards | None
    flannel_source: bytes | None
    evidence_root: Path
    assigned_guests: tuple[GuestBinding, ...] = ()


@dataclass(frozen=True)
class PreparedSoftware:
    """Ordered inventories and module-owned checks for an owner's action subsequence."""

    inventories: tuple[Mapping, ...]
    after_action: Callable[[int], None]

    def __post_init__(self):
        if not isinstance(self.inventories, tuple) or not callable(self.after_action):
            raise ValueError("Invalid prepared software inventories or callback")


@dataclass(frozen=True)
class SoftwareRuntime:
    """Pure module admission/base recipe and authenticated read-only preparation."""

    module_type: str
    preflight: Callable[..., None]
    base_recipe: Callable[["ModuleSelection", str], "BaseRecipe"]
    prepare: Callable[[SoftwareContext], PreparedSoftware]
    verify_retained: Callable[[SoftwareContext, RetainedSoftwareEvidence], None] | None = None

    def __post_init__(self):
        if not isinstance(self.module_type, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]*", self.module_type,
        ):
            raise ValueError("Invalid software runtime module type")
        if not all(callable(callback) for callback in
                   (self.preflight, self.base_recipe, self.prepare)):
            raise ValueError("Invalid software runtime callback")
        if self.verify_retained is not None and not callable(self.verify_retained):
            raise ValueError("Invalid retained software verification callback")


@dataclass(frozen=True)
class RetainedSoftwareEvidence:
    """Admitted predecessor and authenticated source metadata, never staged image authority."""

    prior: PreparedLock
    state: DeploymentState
    directory: Path
    receipt_sha256: str
    images: PreparedImageBatch
    registry_authority: str
    registry_namespace: str | None = None


def _load_installed_runtime(descriptor, repo_root):
    """Load only the nonsymlink runtime sibling of a stamped installed descriptor."""
    root = Path(repo_root)
    if not root.is_absolute() or root != root.resolve(strict=True):
        raise ValueError("Module runtime root must be canonical and nonsymlink")
    package = root / "modules" / descriptor.kind.value / descriptor.name
    expected = package / "descriptor.py"
    # Injected registries and replaced callbacks have no trusted installed association.
    if descriptor._origin != expected:  # pylint: disable=protected-access
        raise ValueError("Module descriptor origin differs from its selected installed package")
    for directory in (root, root / "modules", package.parent, package):
        if directory.is_symlink():
            raise ValueError(f"Module runtime directory is a symlink: {directory}")
        if not directory.is_dir():
            raise ValueError(f"Module runtime directory is missing: {directory}")
    path = package / "runtime.py"
    for source in (expected, path):
        if source.is_symlink():
            raise ValueError(f"Module runtime source is a symlink: {source}")
        if not source.is_file():
            raise ValueError(f"Module runtime source is missing: {source}")
    name = f"modules.{descriptor.kind.value}.{descriptor.name}.runtime"
    spec = spec_from_file_location(name, path)
    if spec is None or spec.loader is None or spec.origin != str(path):
        raise ValueError(f"{path}: could not load trusted module runtime")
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
    return module


def load_benchmark_runtime(prepared: PreparedLock, *, repo_root: Path) -> BenchmarkRuntime:
    """Load the exact trusted descriptor sibling and preflight the same prepared lock."""
    selection = prepared.experiment.benchmark
    if selection is None or selection.descriptor.kind != ModuleKind.BENCHMARK:
        raise ValueError("No selected benchmark runtime")
    descriptor = selection.descriptor
    module = _load_installed_runtime(descriptor, repo_root)
    runtime = getattr(module, "RUNTIME", None)
    if not isinstance(runtime, BenchmarkRuntime):
        raise ValueError(f"{descriptor.name}: expected a typed benchmark runtime")
    if runtime.procedure_id != descriptor.name:
        raise ValueError(
            f"{descriptor.name}: benchmark runtime procedure differs from the selected module"
        )
    if runtime.preflight(prepared) is not None:
        raise ValueError(f"{descriptor.name}: benchmark runtime preflight must return None")
    return runtime


def software_action_groups(experiment, plan):
    """Validate generic software ownership and retain each owner's original subsequence."""
    if plan.targets != experiment.run.targets:
        raise ValueError("software intent targets differ from the resolved plan")
    phase, = (phase for phase in plan.phases if phase.phase == "software")
    selected = {
        ModuleIdentity(ModuleKind.SOFTWARE, module.id): module for module in experiment.software
    }
    if len(selected) != len(experiment.software):
        raise ValueError("duplicate selected software owner")
    actions = {owner: [] for owner in selected}
    for entry in phase.actions:
        module = selected.get(entry.owner)
        action = entry.action
        if (module is None or module.descriptor.name != entry.owner_type
            or not isinstance(action, PlaybookAction)):
            raise ValueError("invalid scoped software action owner or extra variables")
        ids = action.vm_ids
        if (not isinstance(ids, tuple) or not ids or not all(is_int(vm_id) for vm_id in ids)
            or tuple(sorted(set(ids))) != ids or not set(ids) <= set(module.assigned_vm_ids)):
            raise ValueError(f"{module.id}: action must target its exact assigned guests")
        path = PurePosixPath(action.playbook)
        if not isinstance(action.extra_vars, Mapping):
            raise ValueError(f"{module.id}: invalid software action variables")
        if (path.is_absolute() or ".." in path.parts or len(path.parts) < 2
            or path.parts[0] not in {"playbooks", "modules"}
            or path.suffix not in {".yml", ".yaml"}):
            raise ValueError(f"{module.id}: invalid software playbook action")
        actions[entry.owner].append(entry)
    if any(not owned for owned in actions.values()):
        raise ValueError("scoped software plan must include every selected module")
    owners = {f"software.module:{module.id}" for module in experiment.software}
    if any(image.owner not in owners for image in phase.images):
        raise ValueError("software phase image owner differs from its selected modules")
    return MappingProxyType({owner: tuple(owned) for owner, owned in actions.items()})


def load_software_runtimes(experiment, plan, *, repo_root):
    """Admit every selected installed software owner using canonical experiment/plan refs."""
    actions = software_action_groups(experiment, plan)
    runtimes = {}
    for selection in experiment.software:
        if selection.descriptor.kind != ModuleKind.SOFTWARE:
            raise ValueError("selected software descriptor has the wrong module kind")
        module = _load_installed_runtime(selection.descriptor, repo_root)
        runtime = getattr(module, "RUNTIME", None)
        if not isinstance(runtime, SoftwareRuntime):
            raise ValueError(f"{selection.id}: expected a typed software runtime")
        if runtime.module_type != selection.descriptor.name:
            raise ValueError(f"{selection.id}: software runtime differs from the selected module")
        owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
        if runtime.preflight(experiment, plan, selection, actions[owner]) is not None:
            raise ValueError(f"{selection.id}: software preflight must return None")
        runtimes[owner] = runtime
    return MappingProxyType(runtimes)
