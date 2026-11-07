"""Offline installed-module association, lazy loading and preflight dispatch checks."""

from dataclasses import replace
import builtins
from importlib.util import resolve_name
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from input.configuration.descriptor_discovery import ModuleKind, discover_modules
from input.configuration.resolved_lock import load_lock, prepare_lock, write_lock
from modules.runtime_dispatch import (
    BenchmarkRuntime, load_benchmark_runtime, load_software_runtimes,
)
from tests.unit import test_ordinary_workload as ordinary_fixture
from tests.unit import test_owned_plan as classification_fixture


_ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_NAME = "modules.benchmarks.ordinary_workload.runtime"


class RuntimeDispatchTests(unittest.TestCase):
    """Only the selected installed sibling can provide an executable runtime."""

    def setUp(self):
        self.fixture = ordinary_fixture.OrdinaryWorkloadTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.prepared = prepare_lock(self.fixture.resolve())
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo)

    def installed(self, name="third", folder=None, runtime=None):
        """Install a fixture descriptor and runtime without editing the dispatcher."""
        directory = self.repo / "modules" / "benchmarks" / (folder or name)
        directory.mkdir(parents=True)
        descriptor = directory / "descriptor.py"
        descriptor.write_text(
            "from dataclasses import replace\n"
            "from modules.benchmarks.ordinary_workload.descriptor import DESCRIPTOR as BASE\n"
            f"DESCRIPTOR = replace(BASE, name={name!r})\n",
            encoding="utf-8",
        )
        (directory / "runtime.py").write_text(runtime or (
            "from modules.runtime_dispatch import BenchmarkRuntime\n"
            "SEEN = []\n"
            "def preflight(prepared):\n"
            "    SEEN.append(prepared)\n"
            "def run(*arguments):\n"
            "    raise RuntimeError('fixture must not execute')\n"
            "def finalize(completion):\n"
            "    raise RuntimeError('fixture must not execute')\n"
            f"RUNTIME = BenchmarkRuntime({name!r}, preflight, run, finalize)\n"
        ), encoding="utf-8")
        registry = discover_modules(self.repo / "modules")
        selected = replace(self.prepared.experiment.benchmark,
                           descriptor=registry[(ModuleKind.BENCHMARK, name)])
        return prepare_lock(replace(self.prepared.experiment, benchmark=selected)), directory

    def test_selected_runtime_ignores_cache_restores_it_and_receives_same_lock(self):
        """Fresh verified sibling loading does not trust an existing sys.modules entry."""
        prepared, _ = self.installed()
        name = "modules.benchmarks.third.runtime"
        cached = SimpleNamespace(RUNTIME="foreign")
        with mock.patch.dict(sys.modules, {name: cached}):
            runtime = load_benchmark_runtime(prepared, repo_root=self.repo)
            self.assertIs(sys.modules[name], cached)
        self.assertEqual(runtime.procedure_id, "third")
        self.assertIs(runtime.preflight.__globals__["SEEN"][0], prepared)
        self.assertIsInstance(runtime, BenchmarkRuntime)

    def test_classification_runtime_loads_its_installed_preflight_binding(self):
        """The same loader admits classification without a procedure-name switch."""
        # pylint: disable=protected-access
        fixture = classification_fixture.OwnedPlanTests()
        fixture.setUp()
        prepared = prepare_lock(fixture._pinned_experiment())
        runtime = load_benchmark_runtime(prepared, repo_root=_ROOT)
        self.assertEqual(runtime.procedure_id, "image_classification")

    def test_failed_import_restores_previous_qualified_module(self):
        """Failed imports leave the caller's module table unchanged."""
        prepared, _ = self.installed(runtime="raise RuntimeError('broken runtime')\n")
        name = "modules.benchmarks.third.runtime"
        previous = object()
        with mock.patch.dict(sys.modules, {name: previous}):
            with self.assertRaisesRegex(RuntimeError, "broken runtime"):
                load_benchmark_runtime(prepared, repo_root=self.repo)
            self.assertIs(sys.modules[name], previous)

    def test_success_without_cached_entry_restores_absence(self):
        """Temporary runtime registration also supports local postponed dataclasses."""
        prepared, path = self.installed()
        source = (path / "runtime.py").read_text(encoding="utf-8")
        (path / "runtime.py").write_text(
            "from __future__ import annotations\nfrom dataclasses import dataclass\n"
            "@dataclass\nclass Local:\n    value: str\n" + source, encoding="utf-8",
        )
        name = "modules.benchmarks.third.runtime"
        self.assertNotIn(name, sys.modules)
        load_benchmark_runtime(prepared, repo_root=self.repo)
        self.assertNotIn(name, sys.modules)

    def test_unstamped_replaced_descriptor_is_configuration_valid_but_not_runnable(self):
        """Injected descriptor callbacks have no installed execution provenance."""
        descriptor = replace(self.prepared.experiment.benchmark.descriptor)
        prepared = prepare_lock(replace(
            self.prepared.experiment,
            benchmark=replace(self.prepared.experiment.benchmark, descriptor=descriptor),
        ))
        with self.assertRaisesRegex(ValueError, "origin"):
            load_benchmark_runtime(prepared, repo_root=_ROOT)

    def test_software_dispatch_reuses_exact_installed_origin_association(self):
        """Software injection remains configurable but cannot bypass runtime provenance."""
        experiment = self.prepared.experiment
        selected, = experiment.software
        changed = replace(experiment, software=(replace(
            selected, descriptor=replace(selected.descriptor),
        ),))
        with self.assertRaisesRegex(ValueError, "origin"):
            load_software_runtimes(changed, self.prepared.plan, repo_root=_ROOT)

    def test_name_package_mismatch_and_wrong_root_reject_before_runtime_import(self):
        """A descriptor's display name cannot select another package's runtime."""
        for folder, root in (("alias", None), ("third", _ROOT)):
            with self.subTest(folder=folder):
                prepared, path = self.installed(
                    name="aliased" if folder == "alias" else "third", folder=folder,
                )
                marker = path / "executed"
                (path / "runtime.py").write_text(
                    f"from pathlib import Path\nPath({str(marker)!r}).touch()\n",
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "origin"):
                    load_benchmark_runtime(prepared, repo_root=root or self.repo)
                self.assertFalse(marker.exists())

    def test_missing_and_symlinked_runtime_fail_closed(self):
        """Every loaded source component must belong to the selected trusted package."""
        prepared, path = self.installed()
        runtime = path / "runtime.py"
        source = runtime.read_text(encoding="utf-8")
        runtime.unlink()
        with self.assertRaisesRegex(ValueError, "runtime"):
            load_benchmark_runtime(prepared, repo_root=self.repo)
        target = self.repo / "outside.py"
        target.write_text(source, encoding="utf-8")
        runtime.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symlink"):
            load_benchmark_runtime(prepared, repo_root=self.repo)

    def test_replaced_package_component_is_rejected(self):
        """A symlink introduced after discovery cannot redirect runtime loading."""
        prepared, path = self.installed()
        moved = path.with_name("moved")
        path.rename(moved)
        path.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            load_benchmark_runtime(prepared, repo_root=self.repo)

    def test_every_installed_path_component_rejects_symlinks_after_discovery(self):
        """Module root, kind, package and descriptor cannot be redirected after stamping."""
        for relative in (
            "modules", "modules/benchmarks", "modules/benchmarks/third",
            "modules/benchmarks/third/descriptor.py",
        ):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as root:
                self.repo = Path(root)
                prepared, _ = self.installed()
                original = self.repo / relative
                moved = original.with_name(original.name + "-saved")
                original.rename(moved)
                original.symlink_to(moved, target_is_directory=moved.is_dir())
                with self.assertRaisesRegex(ValueError, "symlink"):
                    load_benchmark_runtime(prepared, repo_root=self.repo)

    def test_missing_invalid_export_and_procedure_mismatch_reject(self):
        """A loaded file must export the exact typed procedure contract."""
        for index, code in enumerate((
            "RUNTIME = object()\n",
            "from modules.runtime_dispatch import BenchmarkRuntime\n"
            "RUNTIME = BenchmarkRuntime('wrong', lambda p: None, "
            "lambda *a: None, lambda c: None)\n",
            "from modules.runtime_dispatch import BenchmarkRuntime\n"
            "RUNTIME = BenchmarkRuntime('third2', None, lambda *a: None, lambda c: None)\n",
            "from modules.runtime_dispatch import BenchmarkRuntime\n"
            "RUNTIME = BenchmarkRuntime('third3', lambda p: False, "
            "lambda *a: None, lambda c: None)\n",
        )):
            with self.subTest(index=index):
                prepared, _ = self.installed(name=f"third{index}", runtime=code)
                with self.assertRaisesRegex(ValueError, "runtime|procedure|callback"):
                    load_benchmark_runtime(prepared, repo_root=self.repo)

    def test_module_preflight_failure_propagates_before_any_runtime_execution(self):
        """Loading admits a module only after its pure plan preflight succeeds."""
        prepared, _ = self.installed(runtime=(
            "from modules.runtime_dispatch import BenchmarkRuntime\n"
            "def preflight(prepared):\n"
            "    raise ValueError('unsupported module plan')\n"
            "RUNTIME = BenchmarkRuntime('third', preflight, lambda *a: None, lambda c: None)\n"
        ))
        with self.assertRaisesRegex(ValueError, "unsupported module plan"):
            load_benchmark_runtime(prepared, repo_root=self.repo)

    def test_resolve_prepare_and_lock_replay_do_not_import_runtime(self):
        """Pure configuration succeeds even when a cached runtime is unusable."""
        poison = SimpleNamespace(RUNTIME="cannot execute")
        original_import = builtins.__import__

        def configuration_import(name, globals_=None, locals_=None, fromlist=(), level=0):
            qualified = resolve_name("." * level + name, globals_["__package__"]) if level else name
            if qualified.startswith("modules.") and (
                qualified.endswith(".runtime") or "runtime" in (fromlist or ())
            ):
                raise AssertionError("configuration imported runtime code")
            return original_import(name, globals_, locals_, fromlist, level)

        with mock.patch.dict(sys.modules, {_RUNTIME_NAME: poison}), (
            mock.patch("modules.runtime_dispatch.spec_from_file_location",
                       side_effect=AssertionError("configuration attempted runtime admission"))
        ), (
            mock.patch("builtins.__import__", side_effect=configuration_import)
        ):
            experiment = self.fixture.resolve()
            prepared = prepare_lock(experiment)
            lock = self.repo / "lock.json"
            write_lock(lock, experiment)
            replayed, _ = load_lock(lock)
            self.assertEqual(replayed, prepared.experiment)
            self.assertIs(sys.modules[_RUNTIME_NAME], poison)
        runtime = load_benchmark_runtime(prepared, repo_root=_ROOT)
        self.assertEqual(runtime.procedure_id, "ordinary_workload")
