"""Admit selected installed benchmark runtimes after pure lock preparation."""

from __future__ import annotations

from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING, Callable

from input.configuration.descriptor_discovery import ModuleKind

if TYPE_CHECKING:
    from input.configuration.resolved_lock import PreparedLock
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


def load_benchmark_runtime(prepared: PreparedLock, *, repo_root: Path) -> BenchmarkRuntime:
    """Load the exact trusted descriptor sibling and preflight the same prepared lock."""
    selection = prepared.experiment.benchmark
    if selection is None or selection.descriptor.kind != ModuleKind.BENCHMARK:
        raise ValueError("No selected benchmark runtime")
    descriptor = selection.descriptor
    root = Path(repo_root)
    if not root.is_absolute() or root != root.resolve(strict=True):
        raise ValueError("Benchmark runtime root must be canonical and nonsymlink")
    package = root / "modules" / descriptor.kind.value / descriptor.name
    expected = package / "descriptor.py"
    # Injected registries and replaced callbacks have no trusted installed association.
    if descriptor._origin != expected:  # pylint: disable=protected-access
        raise ValueError("Benchmark descriptor origin differs from its selected installed package")
    for directory in (root, root / "modules", package.parent, package):
        if directory.is_symlink():
            raise ValueError(f"Benchmark runtime directory is a symlink: {directory}")
        if not directory.is_dir():
            raise ValueError(f"Benchmark runtime directory is missing: {directory}")
    path = package / "runtime.py"
    for source in (expected, path):
        if source.is_symlink():
            raise ValueError(f"Benchmark runtime source is a symlink: {source}")
        if not source.is_file():
            raise ValueError(f"Benchmark runtime source is missing: {source}")
    name = f"modules.{descriptor.kind.value}.{descriptor.name}.runtime"
    spec = spec_from_file_location(name, path)
    if spec is None or spec.loader is None or spec.origin != str(path):
        raise ValueError(f"{path}: could not load trusted benchmark runtime")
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
    runtime = getattr(module, "RUNTIME", None)
    if not isinstance(runtime, BenchmarkRuntime):
        raise ValueError(f"{path}: expected a typed benchmark runtime")
    if runtime.procedure_id != descriptor.name:
        raise ValueError(f"{path}: benchmark runtime procedure differs from the selected module")
    if runtime.preflight(prepared) is not None:
        raise ValueError(f"{path}: benchmark runtime preflight must return None")
    return runtime
