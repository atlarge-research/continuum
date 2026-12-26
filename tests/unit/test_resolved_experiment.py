"""Offline tests for the BR23 config and descriptor contracts."""

import dataclasses
import hashlib
import subprocess
import sys
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

from input.configuration import descriptor_discovery
from input.configuration.resolve_experiment import resolve_experiment

ROOT = Path(__file__).resolve().parents[2]
CASE = ROOT / "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"


class ResolvedExperimentTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.path = Path(workspace.name) / "experiment.yaml"
        self.profile = self.path.with_name("software.yaml")
        self.experiment = yaml.safe_load(CASE.read_bytes())
        self.experiment["run"]["targets"] = ["benchmark", "software", "infrastructure"]
        self.experiment["use"]["software"] = str(self.profile)
        profile = ROOT / "configs/profiles/software/k8s-endpoint-runtime.yaml"
        self.software = yaml.safe_load(profile.read_bytes())
        self.descriptors = descriptor_discovery.discover_modules()

    def resolve(self):
        self.path.write_text(yaml.safe_dump(self.experiment), encoding="utf-8")
        self.profile.write_text(yaml.safe_dump(self.software), encoding="utf-8")
        return resolve_experiment(self.path, descriptors=self.descriptors)

    def test_real_kubernetes_image_case(self):
        result = self.resolve()
        self.assertEqual(result, self.resolve())
        self.assertEqual(result.run.targets, ("infrastructure", "software", "benchmark"))
        self.assertEqual(result.run.registry_refresh, "missing")
        self.assertFalse(result.run.prepare_for_resume)
        self.assertIsNone(result.run.required_prior_phase)
        self.assertEqual(result.provider.descriptor.name, "qemu")
        self.assertTrue(result.provider.config["netperf"])
        self.assertEqual(result.provider.config["ip"]["middle"], 101)
        self.assertEqual(
            [(vm.vm_id, vm.cluster_id, vm.spec.cores) for vm in result.infrastructure.resources],
            [
                (1, "cloud-1", 2),
                (2, "cloud-1", 2),
                (3, "endpoint-1", 1),
                (4, "endpoint-1", 1),
            ],
        )
        self.assertEqual(
            [module.id for module in result.software], ["k8s-main", "endpoint-runtime"]
        )
        self.assertEqual(result.software[0].config["kube_version"], "v1.27.0")
        self.assertEqual(result.benchmark.config["frequency"], 5)
        self.assertEqual(result.benchmark.config["duration"], 30)
        self.assertEqual(result.benchmark.tags["benchmark.role"], "classify")
        self.assertIn(
            (self.path, hashlib.sha256(self.path.read_bytes()).hexdigest()),
            [(source.path, source.sha256) for source in result.sources],
        )
        with self.assertRaises(TypeError):
            result.provider.config["ip"]["middle"] = 200
        with self.assertRaises(TypeError):
            result.infrastructure.resources[0].tags["tier"] = "edge"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.infrastructure.resources[0].spec.cores = 99

    def test_registry_refresh_defaults_to_missing_and_normalizes_all(self):
        """Refresh remains an experiment option even when no legacy adapter runs."""
        run = self.experiment["run"]
        run.pop("registry_refresh", None)
        self.assertEqual(self.resolve().run.registry_refresh, "missing")
        for source, expected in ((" MISSING ", "missing"), (" All ", "all")):
            with self.subTest(source=source):
                run["registry_refresh"] = source
                self.assertEqual(self.resolve().run.registry_refresh, expected)

    def test_rejects_retired_run_flags(self):
        """Old flags must fail before provisioning, even when set to false."""
        for key in ("dry_run", "clean"):
            for value in (False, True):
                with self.subTest(key=key, value=value), mock.patch.dict(
                    self.experiment["run"], {key: value},
                ):
                    with self.assertRaisesRegex(ValueError, rf"run\.{key}: unexpected key"):
                        self.resolve()

    def test_rejects_invalid_or_misplaced_registry_refresh(self):
        """Only supported run-level refresh modes may affect image selection."""
        for mode in ("off", "on", "always", True, False, 0, [], {}):
            with self.subTest(mode=mode), mock.patch.dict(
                self.experiment["run"], registry_refresh=mode,
            ):
                with self.assertRaisesRegex(ValueError, r"run\.registry_refresh:"):
                    self.resolve()
        for section, key, value in (
            ("run", "image_prefetch", "off"),
            ("infrastructure", "image_prefetch", "on"),
            ("infrastructure", "registry_refresh", "all"),
        ):
            with self.subTest(section=section, key=key, value=value):
                with mock.patch.dict(self.experiment[section], {key: value}):
                    with self.assertRaisesRegex(ValueError, rf"{section}\.{key}:"):
                        self.resolve()

    def test_inline_sections_cannot_override_referenced_profiles(self):
        """Valid references must not hide an unexpected section in the experiment."""
        for key, value in (
            ("provider", {"name": "qemu", "config": {}}),
            ("software", {"modules": []}),
        ):
            with self.subTest(key=key), mock.patch.dict(self.experiment, {key: value}):
                with self.assertRaises(ValueError) as raised:
                    self.resolve()
                self.assertIn(f"{self.path.name}: {key}: unexpected key", str(raised.exception))

    def test_each_document_requires_its_own_kind_and_integer_version(self):
        """Change only the header, including YAML values that compare equal to integer 1."""
        environment = yaml.safe_load(self.resolve().sources[1].path.read_bytes())
        env_path = self.path.with_name("environment.yaml")
        self.experiment["use"]["environment"] = str(env_path)
        for path, document, wrong_kind in (
            (self.path, self.experiment, "ContinuumEnvironment"),
            (env_path, environment, "ContinuumSoftware"),
            (self.profile, self.software, "ContinuumExperiment"),
        ):
            for key, value, expected in (
                ("kind", wrong_kind, document["kind"]),
                ("schema_version", 2, "integer 1"),
                ("schema_version", True, "integer 1"),
                ("schema_version", 1.0, "integer 1"),
            ):
                with self.subTest(path=path, value=value), mock.patch.dict(document, {key: value}):
                    env_path.write_text(yaml.safe_dump(environment), encoding="utf-8")
                    with self.assertRaises(ValueError) as raised:
                        self.resolve()
                    self.assertIn(f"{path.name}: {key}: must be {expected}", str(raised.exception))

    def test_invalid_vm_limits_and_network_overrides(self):
        """Reject booleans and numbers the runtime cannot represent."""
        infrastructure = self.experiment["infrastructure"]
        spec = infrastructure["clusters"][0]["resources"]["vms"]["spec"]
        for key in ("memory_gb", "cpu_quota", "storage_read_mbps", "storage_write_mbps"):
            for value in (True, -0.5, 10**400):
                with self.subTest(key=key, value=value), mock.patch.dict(spec, {key: value}):
                    with self.assertRaisesRegex(ValueError, rf"spec\.{key}: must be finite"):
                        self.resolve()
        overrides = infrastructure["network"]["overrides"]
        for value in (True, 10**400):
            with self.subTest(value=value), mock.patch.dict(overrides, cloud_latency_avg=value):
                with self.assertRaisesRegex(ValueError, "cloud_latency_avg: must be finite"):
                    self.resolve()

    def test_network_defaults_require_omission(self):
        """An explicit null must never silently select default network behavior."""
        infrastructure = self.experiment["infrastructure"]
        for value in (None, {"overrides": None}):
            with self.subTest(network=value), mock.patch.dict(infrastructure, network=value):
                with self.assertRaisesRegex(ValueError, "must be a mapping"):
                    self.resolve()
        del infrastructure["network"]
        infrastructure["clusters"][0]["id"] = " cloud-1 "
        resolved = self.resolve().infrastructure
        self.assertEqual(resolved.resources[0].cluster_id, "cloud-1")
        self.assertFalse(resolved.network.emulation)
        self.assertEqual(resolved.network.wireless_preset, "4g")
        self.assertEqual(resolved.network.overrides, {})

    def test_distinct_specs_in_same_tier(self):
        self.experiment["infrastructure"]["clusters"].append(
            {"id": "cloud-0", "tier": "cloud", "resources": {"vms": {"count": 1}}}
        )
        result = self.resolve()
        self.assertEqual(
            [(vm.cluster_id, vm.spec.cores) for vm in result.infrastructure.resources[:3]],
            [("cloud-0", 1), ("cloud-1", 2), ("cloud-1", 2)],
        )
        self.assertEqual(result.software[0].assigned_vm_ids, (2, 3))

    def test_kubernetes_default_and_software_emitted_role(self):
        del self.software["software"]["modules"][0]["config"]["kube_version"]
        self.experiment["benchmark"]["assign_to"]["match"]["role"] = "worker"
        result = self.resolve()
        self.assertEqual(result.software[0].config["kube_version"], "v1.27.0")
        self.assertEqual(result.benchmark.assigned_vm_ids, (2,))
        self.assertEqual(result.infrastructure.resources[0].tags["role"], "controller")

    def test_endpoint_runtime_requires_full_participant_scope(self):
        self.experiment["infrastructure"]["clusters"].append(
            {"id": "endpoint-2", "tier": "endpoint", "resources": {"vms": {"count": 1}}}
        )
        with self.assertRaisesRegex(ValueError, "capability.endpoint_runtime"):
            self.resolve()
        self.software["software"]["modules"].pop()
        with self.assertRaisesRegex(ValueError, "capability.endpoint_runtime"):
            self.resolve()

    def test_kubernetes_controller_cannot_be_assigned_to_an_endpoint(self):
        self.software["software"]["modules"][0]["assign_to"] = {"match": {"cluster": "endpoint-1"}}
        with self.assertRaisesRegex(ValueError, "Kubernetes requires cloud VM assignments"):
            self.resolve()

    def test_software_free_and_resume_phases(self):
        self.experiment["run"]["targets"] = ["benchmark"]
        self.assertEqual(self.resolve().run.required_prior_phase, "software")
        self.software["software"]["modules"].clear()
        self.experiment["run"]["targets"] = ["infrastructure", "benchmark"]
        with self.assertRaisesRegex(ValueError, "requires the software phase"):
            self.resolve()
        del self.experiment["benchmark"]
        self.experiment["infrastructure"]["clusters"].pop()
        for targets, required in [
            (["infrastructure", "software"], None),
            (["software"], "infrastructure"),
        ]:
            with self.subTest(targets=targets):
                self.experiment["run"]["targets"] = targets
                result = self.resolve()
                self.assertEqual(result.software, ())
                self.assertEqual(result.run.required_prior_phase, required)

    def test_software_phase_requires_endpoint_runtime_on_an_endpoint(self):
        del self.experiment["benchmark"]
        self.experiment["run"]["targets"] = ["infrastructure", "software"]
        endpoint_runtime = self.software["software"]["modules"].pop()
        with self.assertRaisesRegex(ValueError, "capability.endpoint_runtime"):
            self.resolve()
        endpoint_runtime["assign_to"] = {"match": {"cluster": "cloud-1"}}
        self.software["software"]["modules"].append(endpoint_runtime)
        with self.assertRaisesRegex(ValueError, "capability.endpoint_runtime"):
            self.resolve()
        endpoint_runtime["assign_to"] = {"match": {"cluster": "endpoint-1"}}
        self.assertEqual(self.resolve().software[1].assigned_vm_ids, (3, 4))

    def test_infrastructure_only_needs_no_endpoint_software(self):
        del self.experiment["benchmark"]
        self.experiment["run"]["targets"] = ["infrastructure"]
        self.software["software"]["modules"].clear()
        result = self.resolve()
        self.assertEqual(result.software, ())
        self.assertEqual(result.infrastructure.resources[-1].tier, "endpoint")

    def test_alternative_provider_can_provision_but_cannot_prepare_or_resume(self):
        root = self.path.parent / "test_modules"
        module = root / "infrastructure" / "alternate" / "descriptor.py"
        module.parent.mkdir(parents=True)
        module.write_text(
            "from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind\n"
            "DESCRIPTOR = ModuleDescriptor(ModuleKind.INFRASTRUCTURE, 'alternate')\n",
            encoding="utf-8",
        )
        self.descriptors = self.descriptors | descriptor_discovery.discover_modules(root)
        environment = self.path.with_name("environment.yaml")
        environment.write_text(
            "schema_version: 1\nkind: ContinuumEnvironment\nprovider: {name: alternate}\n",
            encoding="utf-8",
        )
        self.experiment["use"]["environment"] = str(environment)
        del self.experiment["benchmark"]
        self.experiment["run"]["targets"] = ["infrastructure"]
        self.assertEqual(self.resolve().provider.descriptor.name, "alternate")
        self.experiment["run"]["prepare_for_resume"] = True
        with self.assertRaisesRegex(ValueError, "requires QEMU"):
            self.resolve()
        self.experiment["run"] = {"targets": ["software"]}
        with self.assertRaisesRegex(ValueError, "requires QEMU"):
            self.resolve()

    def test_rejects_retired_software_even_for_infrastructure_only(self):
        """Reject unsupported software before planning any guests."""
        del self.experiment["benchmark"]
        self.experiment["run"]["targets"] = ["infrastructure"]
        module = self.software["software"]["modules"][0]
        for name in ("mist", "openfaas"):
            with self.subTest(name=name):
                module.update(type=name, config={})
                with self.assertRaisesRegex(ValueError, f"unknown software module {name!r}"):
                    self.resolve()

    def test_rejects_retired_target_and_pipeline(self):
        self.experiment["run"]["targets"][-1] = "application"
        with self.assertRaisesRegex(ValueError, "unsupported run target 'application'"):
            self.resolve()
        self.experiment["run"]["targets"][-1] = "infrastructure"
        self.experiment["benchmark"] = {"pipeline": [self.experiment["benchmark"]]}
        with self.assertRaisesRegex(ValueError, "benchmark.pipeline"):
            self.resolve()

    def test_benchmark_and_requested_phases_must_agree(self):
        """Require one benchmark definition exactly when its phase is requested."""
        with mock.patch.dict(self.experiment["run"], targets=["infrastructure", "software"]):
            with self.assertRaisesRegex(ValueError, "requires the benchmark run target"):
                self.resolve()
        del self.experiment["benchmark"]
        with self.assertRaisesRegex(ValueError, "benchmark: must be a mapping"):
            self.resolve()

    def test_resume_preparation_requires_a_boolean_and_infrastructure_only(self):
        """Refuse ambiguous resume preparation before planning a deployment."""
        run = self.experiment["run"]
        with mock.patch.dict(run, targets=["infrastructure"], prepare_for_resume="true"):
            with self.assertRaisesRegex(ValueError, "prepare_for_resume: must be boolean"):
                self.resolve()
        run["prepare_for_resume"] = True
        with self.assertRaisesRegex(ValueError, "prepare_for_resume:.*infrastructure-only"):
            self.resolve()
        del self.experiment["benchmark"]
        run["targets"] = [" infrastructure "]
        resolved = self.resolve().run
        self.assertEqual(resolved.targets, ("infrastructure",))
        self.assertTrue(resolved.prepare_for_resume)

    def test_each_selector_clause_must_match_and_only_software_allows_a_union(self):
        """A valid clause cannot mask an empty one or broaden a benchmark assignment."""
        module = self.software["software"]["modules"][0]
        union = {"any_of": [{"cluster": "cloud-1"}, {"cluster": "missing"}]}
        with mock.patch.dict(module, assign_to=union):
            with self.assertRaisesRegex(ValueError, "missing.*matches no resources"):
                self.resolve()
        self.experiment["benchmark"]["assign_to"] = union
        with self.assertRaisesRegex(ValueError, r"benchmark\.assign_to\.any_of: unexpected"):
            self.resolve()

    def test_selected_modules_need_explicit_options_and_mapping_tags(self):
        """Reject null benchmark fields and a missing software configuration."""
        benchmark = self.experiment["benchmark"]
        for key in ("config", "tags"):
            with self.subTest(key=key), mock.patch.dict(benchmark, {key: None}):
                with self.assertRaisesRegex(ValueError, rf"benchmark\.{key}: must be a mapping"):
                    self.resolve()
        with mock.patch.dict(benchmark, tags={"role": "writer"}):
            with self.assertRaisesRegex(ValueError, r"benchmark\.tags\.role:.*namespaced"):
                self.resolve()
        del self.software["software"]["modules"][0]["config"]
        with self.assertRaisesRegex(ValueError, "config: must be a mapping"):
            self.resolve()

    def test_different_ids_cannot_select_two_orchestrators(self):
        """Distinct instance IDs cannot bypass the orchestrator limit."""
        modules = self.software["software"]["modules"]
        modules.append(dict(modules[0], id="second-orchestrator"))
        with self.assertRaisesRegex(ValueError, "at most one orchestrator"):
            self.resolve()

    def test_rejects_unknown_benchmark_and_module_option(self):
        self.experiment["benchmark"]["type"] = "external.not_installed"
        with self.assertRaisesRegex(ValueError, "unknown benchmark module"):
            self.resolve()
        self.experiment["benchmark"]["type"] = "image_classification"
        self.software["software"]["modules"][0]["config"]["extra"] = False
        with self.assertRaisesRegex(ValueError, "config.extra"):
            self.resolve()

    def replace_descriptor(self, name, **fields):
        key = (descriptor_discovery.ModuleKind.SOFTWARE, name)
        self.descriptors = dict(self.descriptors)
        self.descriptors[key] = dataclasses.replace(self.descriptors[key], **fields)

    def test_module_cannot_supply_its_own_requirement(self):
        requirement = descriptor_discovery.CapabilityRequirement("orchestrator.kubernetes")
        self.replace_descriptor("kubernetes", requires=(requirement,))
        with self.assertRaisesRegex(ValueError, "orchestrator.kubernetes"):
            self.resolve()

    def test_dependency_cycle(self):
        for name, capability in [
            ("kubernetes", "capability.endpoint_runtime"),
            ("endpoint_runtime", "orchestrator.kubernetes"),
        ]:
            requirement = descriptor_discovery.CapabilityRequirement(capability, "experiment")
            self.replace_descriptor(name, requires=(requirement,))
        with self.assertRaisesRegex(ValueError, "dependency cycle"):
            self.resolve()

    def test_conflicting_software_role_tags(self):
        self.replace_descriptor(
            "endpoint_runtime",
            placement_tags=lambda resources, config: {resources[0].vm_id: {"role": "broker"}},
        )
        self.software["software"]["modules"][1]["assign_to"] = {"match": {"cluster": "cloud-1"}}
        with self.assertRaisesRegex(ValueError, "conflicting placement tag.*role"):
            self.resolve()

    def test_placement_callback_cannot_target_unassigned_vm(self):
        self.replace_descriptor(
            "endpoint_runtime",
            placement_tags=lambda resources, config: {1: {"role": "broker"}},
        )
        with self.assertRaisesRegex(ValueError, "unassigned VM 1"):
            self.resolve()

    def test_endpoint_participant_requirement_binds_every_provider_used(self):
        self.experiment["infrastructure"]["clusters"].append(
            {"id": "endpoint-2", "tier": "endpoint", "resources": {"vms": {"count": 1}}}
        )
        self.software["software"]["modules"].append(
            {
                "id": "endpoint-runtime-2",
                "type": "endpoint_runtime",
                "assign_to": {"match": {"cluster": "endpoint-2"}},
                "config": {},
            }
        )
        bindings = self.resolve().capability_bindings
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0].consumer.id, "classify-images")
        self.assertEqual(
            tuple(provider.id for provider in bindings[0].providers),
            ("endpoint-runtime", "endpoint-runtime-2"),
        )

    def test_option_resolver_result_is_immutable_even_with_a_nested_tuple(self):
        self.replace_descriptor(
            "endpoint_runtime",
            resolve_options=lambda options, path, key: {"nested": ({"x": 1},)},
        )
        config = self.resolve().software[1].config
        with self.assertRaises(TypeError):
            config["nested"][0]["x"] = 2

    def test_option_resolver_cannot_return_nonportable_values(self):
        for invalid in ([], {"nested": {(1, 2): "invalid"}}):
            with self.subTest(invalid=invalid):
                self.replace_descriptor(
                    "endpoint_runtime", resolve_options=lambda options, path, key: invalid
                )
                with self.assertRaisesRegex(ValueError, r"software.modules\[1\].config"):
                    self.resolve()

    def test_rejects_ambiguous_and_non_json_yaml(self):
        for suffix in [
            "run: {}",
            "bad: {x: 1, x: 2}",
            "bad: {1: true}",
            "bad: [2026-11-07]",
            "bad: [!!set {value: null}]",
            "bad: [.inf]",
            "bad: &node {ref: *node}",
            "bad: !!map [1, 2]",
        ]:
            with self.subTest(suffix=suffix):
                self.path.write_text(
                    yaml.safe_dump(self.experiment) + suffix + "\n", encoding="utf-8"
                )
                with self.assertRaisesRegex(ValueError, "invalid YAML"):
                    resolve_experiment(self.path, descriptors=self.descriptors)


class ModuleDiscoveryTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)

    def add(self, kind, folder, name):
        descriptor_path = self.root / kind.value / folder / "descriptor.py"
        descriptor_path.parent.mkdir(parents=True)
        descriptor_path.write_text(
            "from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind\n"
            f"DESCRIPTOR = ModuleDescriptor(ModuleKind.{kind.name}, {name!r}, "
            f"software_role={'addon' if kind == descriptor_discovery.ModuleKind.SOFTWARE else None!r})\n",
            encoding="utf-8",
        )
        return descriptor_path

    def test_framework_without_studies_or_development_imports(self):
        """Exercise installed descriptors and planning from a fresh home."""
        source = """
import sys
from pathlib import Path

class FrameworkOnly:
    @staticmethod
    def find_spec(fullname, *args):
        if (fullname.partition(".")[0] in {"projects", "scripts", "tests"}
                or fullname in {"application.application",
                                "application.image_classification.image_classification",
                                "infrastructure.infrastructure", "infrastructure.image_registry",
                                "resource_manager.kubernetes.kubernetes",
                                "resource_manager.plans"}):
            raise AssertionError(f"Framework imports {fullname}")

sys.meta_path.insert(0, FrameworkOnly)
root = Path(sys.argv[1])
sys.path.insert(0, str(root))

from input.configuration.descriptor_discovery import discover_modules, ModuleKind
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock

registry = discover_modules()
assert (ModuleKind.SOFTWARE, "kubecontrol") in registry
case = root / "configs/experiments/template.yaml"
prepared = prepare_lock(resolve_experiment(case, descriptors=registry))
assert len(prepared.experiment.infrastructure.resources) == 2

from importlib import import_module

for kind, name in registry:
    import_module(f"modules.{kind.value}.{name}.runtime")
"""
        subprocess.run(
            [sys.executable, "-I", "-B", "-c", source, str(ROOT)],
            cwd=self.root, env={"HOME": str(self.root)}, check=True, timeout=30,
        )

    def test_add_and_remove_each_kind_without_core_registration(self):
        paths = [self.add(kind, "z_module", "z") for kind in descriptor_discovery.ModuleKind]
        first = self.add(descriptor_discovery.ModuleKind.BENCHMARK, "a_module", "a")
        registry = descriptor_discovery.discover_modules(self.root)
        self.assertEqual(
            [descriptor.name for descriptor in registry.values()], ["z", "z", "a", "z"]
        )
        self.assertEqual(
            {descriptor.kind for descriptor in registry.values()},
            set(descriptor_discovery.ModuleKind),
        )
        for path in paths + [first]:
            path.unlink()
        self.assertEqual(len(descriptor_discovery.discover_modules(self.root)), 0)

    def test_trusted_origin_is_stamped_on_a_fresh_noncomparing_copy(self):
        """Configuration equality ignores provenance, but execution can require it."""
        kind = descriptor_discovery.ModuleKind.BENCHMARK
        path = self.add(kind, "sample", "sample")
        registry = descriptor_discovery.discover_modules(self.root)
        descriptor = registry[(kind, "sample")]
        self.assertEqual(descriptor._origin, path.resolve())
        injected = dataclasses.replace(descriptor)
        self.assertIsNone(injected._origin)
        self.assertEqual(injected, descriptor)
        self.assertNotIn("_origin", repr(descriptor))

    def test_origin_stamp_does_not_mutate_an_exported_descriptor_singleton(self):
        """Two package loads cannot change another descriptor object's provenance."""
        kind = descriptor_discovery.ModuleKind.BENCHMARK
        original = descriptor_discovery.ModuleDescriptor(kind, "sample")
        path = self.add(kind, "sample", "sample")
        path.write_text("from origin_fixture import ORIGINAL as DESCRIPTOR\n", encoding="utf-8")
        with mock.patch.dict("sys.modules", {"origin_fixture": SimpleNamespace(ORIGINAL=original)}):
            loaded = descriptor_discovery.discover_modules(self.root)[(kind, "sample")]
        self.assertIsNot(loaded, original)
        self.assertIsNone(original._origin)
        self.assertEqual(loaded._origin, path.resolve())

    def test_duplicate_registration(self):
        for folder in ("first", "second"):
            self.add(descriptor_discovery.ModuleKind.SOFTWARE, folder, "duplicate")
        with self.assertRaisesRegex(ValueError, "duplicate software module"):
            descriptor_discovery.discover_modules(self.root)

    def test_descriptor_can_define_a_local_dataclass_with_postponed_annotations(self):
        kind = descriptor_discovery.ModuleKind.SOFTWARE
        path = self.add(kind, "sample", "sample")
        path.write_text(
            "from __future__ import annotations\n"
            "from dataclasses import dataclass\n"
            "from typing import ClassVar\n"
            "@dataclass\n"
            "class Options:\n"
            "    VERSION: ClassVar[str] = 'v1'\n" + path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        self.assertIn((kind, "sample"), descriptor_discovery.discover_modules(self.root))

    def test_rejects_symlinked_descriptor(self):
        path = self.add(descriptor_discovery.ModuleKind.SOFTWARE, "original", "original")
        linked = path.parent.parent / "linked" / path.name
        linked.parent.mkdir()
        linked.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "symlink"):
            descriptor_discovery.discover_modules(self.root)
