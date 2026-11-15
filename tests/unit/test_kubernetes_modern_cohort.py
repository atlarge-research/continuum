"""Keep the explicit modern Kubernetes cohort separate from the legacy default."""

from dataclasses import replace
import copy
from pathlib import Path
import unittest

from jinja2 import Template

from infrastructure.qemu.qemu import BaseRecipe
from modules.infrastructure.qemu import runtime as qemu_runtime
from modules.infrastructure.qemu.placement import HostCapacity
from modules.infrastructure.qemu.python_bootstrap import cache_identity
from modules.software.endpoint_runtime import runtime as endpoint_runtime
from modules.software.kubernetes import descriptor, runtime, runtime_assets
from resource_manager.owned_plan import build_plan
from tests.unit import test_owned_plan


class ModernKubernetesCohortTests(unittest.TestCase):
    """Exercise actual configuration, image planning and base-recipe selection."""

    def setUp(self):
        fixture = test_owned_plan.OwnedPlanTests()
        fixture.setUp()
        self.experiment = fixture._pinned_experiment()  # pylint: disable=protected-access
        self.selection = self.experiment.software[0]

    def modern(self):
        """Resolve explicit modern inputs using the real canonical descriptor."""
        pins, _ = test_owned_plan.pilot_pin_fixture()
        config = descriptor.DESCRIPTOR.resolve_options(
            {"kube_version": "v1.35.0", "image_pins": pins}, "fixture", "config",
        )
        selection = replace(self.selection, config=config)
        provider = replace(self.experiment.provider, config={
            **self.experiment.provider.config, "guest_release": "22.04",
        })
        return replace(self.experiment, provider=provider,
                       software=(selection, *self.experiment.software[1:])), selection

    def test_modern_image_aliases_are_used_by_both_planning_and_runtime(self):
        """Prevent the runtime binder from retaining aliases from the default cohort."""
        experiment, selection = self.modern()
        plan = build_plan(experiment)
        declarations = plan.phases[1].images
        aliases = {row.role: row.local_name for row in declarations
                   if row.owner == "software.module:" + selection.id}
        self.assertEqual(aliases["pause"], "pause:3.10.1")
        self.assertEqual(aliases["etcd"], "etcd:3.6.6-0")
        self.assertEqual(aliases["coredns"], "coredns:v1.13.1")
        self.assertEqual(aliases["kube-apiserver"], "kube-apiserver:v1.35.0")
        targets = tuple((vm, vm) for vm in experiment.infrastructure.resources
                        if vm.vm_id in selection.assigned_vm_ids)
        _owner, _selected, expected = runtime_assets._expected_images(  # pylint: disable=protected-access
            selection, targets, declarations,
        )
        self.assertEqual({role: fields[0] for role, fields in expected.items()}, aliases)

    def test_modern_requires_explicit_images(self):
        """Version selection cannot silently introduce unpinned modern images."""
        with self.assertRaisesRegex(ValueError, "pins"):
            descriptor.DESCRIPTOR.resolve_options(
                {"kube_version": "v1.35.0"}, "fixture", "config",
            )

    def test_modern_base_recipe_selects_pinned_jammy_packages(self):
        """Select the maintained runtime and modern repository only on explicit request."""
        _experiment, selection = self.modern()
        recipe = runtime.base_recipe(selection, "127.0.0.1:55023")
        self.assertEqual(recipe.playbooks[0], "modules/software/kubernetes/modern_base.yml")
        self.assertEqual(recipe.variables["continuum_k8s_package_version"], "1.35.0-1.1")
        self.assertEqual(recipe.variables["continuum_containerd_package_version"],
                         "2.3.6-1~ubuntu.22.04~jammy")
        self.assertEqual(recipe.variables["rm_k8s_repo_major"], "v1.35")

    def test_modern_rejects_focal_before_any_runtime_effect(self):
        """Reject an incompatible guest without touching an owned VM."""
        experiment, selection = self.modern()
        experiment = replace(experiment, provider=replace(experiment.provider, config={
            **experiment.provider.config, "guest_release": "20.04",
        }))
        plan = build_plan(experiment)
        actions = tuple(row for row in plan.phases[1].actions if row.owner.id == selection.id)
        with self.assertRaisesRegex(ValueError, "22.04"):
            runtime.preflight(experiment, plan, selection, actions)

    def test_old_recipe_and_aliases_remain_unchanged(self):
        """Preserve the existing exact base recipe and declared image aliases."""
        recipe = runtime.base_recipe(self.selection, "127.0.0.1:55023")
        self.assertEqual(recipe.playbooks, (
            "playbooks/resource_manager/k8s_base_install.yml",
            "playbooks/infrastructure/common_base_install.yml",
        ))
        self.assertEqual(dict(recipe.variables), {
            "registry_ip": "127.0.0.1:55023",
            "continuum_k8s_package_version": "1.27.0-2.1",
            "continuum_containerd_package_version": "1.7.27-1",
            "continuum_install_binary_override": False,
            "continuum_kubeversion": "1.27.0", "continuum_kubeversion_major": "v1.27",
            "continuum_kubeversionstrp": "v1270", "kubeversion": "1.27.0",
            "kubeversion_major": "v1.27", "kubeversionstrp": "v1270",
        })
        aliases = {row.role: row.local_name
                   for row in build_plan(self.experiment).phases[1].images
                   if row.owner == "software.module:" + self.selection.id}
        self.assertEqual(aliases["pause"], "pause:3.9")
        self.assertEqual(aliases["etcd"], "etcd:3.5.7-0")

    def test_modern_role_closure_does_not_enter_old_base_metadata(self):
        """Exercise QEMU's actual recipe loader and fingerprint closure for both cohorts."""
        root = Path(__file__).resolve().parents[2]
        for experiment in (self.experiment, self.modern()[0]):
            experiment = replace(experiment, provider=replace(experiment.provider, config={
                **experiment.provider.config, "base_path": "/tmp/continuum-cohort-plan-only",
            }))
            release = experiment.provider.config.get("guest_release", "20.04")
            recipes = {}
            for selection in experiment.software:
                owner = runtime if selection.descriptor.name == "kubernetes" else endpoint_runtime
                recipe = owner.base_recipe(selection, "127.0.0.1:55023")
                recipes[selection.id] = BaseRecipe(recipe.playbooks, {
                    **recipe.variables, **cache_identity(release),
                })
            launch = qemu_runtime.plan(experiment, (HostCapacity("local", tuple(range(8))),),
                                       repo_root=root, username="operator", base_recipes=recipes)
            name = launch.owner.base_names[0]
            metadata = qemu_runtime.qemu._expected_base_image_metadata(  # pylint: disable=protected-access
                launch.config, (launch.owner,), name,
            )
            paths = [row["path"] for row in metadata["base_install_fingerprints"]]
            modern = experiment.software[0].config["kube_version"] == "v1.35.0"
            self.assertEqual(any("modern_containerd" in path for path in paths), modern)
            self.assertEqual(any(path.endswith("config.toml.j2") for path in paths), modern)


class ModernContainerdEvidenceTests(unittest.TestCase):
    """Reject missing or inconsistent native CRI observations on the modern path."""

    def info(self):
        """Model the documented 2.3 runtime-only CRI status structure."""
        return {
            "status": {"conditions": [
                {"type": "RuntimeReady", "status": True},
                {"type": "NetworkReady", "status": False},
            ]},
            "config": {"containerd": {
                "defaultRuntimeName": "runc", "runtimes": {"runc": {
                    "runtimeType": "io.containerd.runc.v2", "options": {"SystemdCgroup": True},
                }},
            }},
        }

    def test_native_runtime_config_is_required_without_pre_cni_network_readiness(self):
        """Check actual runtime readiness while allowing the fresh CNI boundary."""
        runtime_assets.check_modern_containerd_info(self.info(), network_ready=False)
        for mutate in (
            lambda value: value.pop("config"),
            lambda value: value["status"]["conditions"][0].update(status=False),
            lambda value: value["config"]["containerd"].update(defaultRuntimeName="other"),
            lambda value: value["config"]["containerd"]["runtimes"]["runc"]["options"].update(
                SystemdCgroup="true"),
        ):
            value = self.info()
            mutate(value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                runtime_assets.check_modern_containerd_info(value, network_ready=False)

    def test_network_readiness_is_required_after_flannel(self):
        """Do not accept final software readiness before networking works."""
        with self.assertRaises(ValueError):
            runtime_assets.check_modern_containerd_info(self.info(), network_ready=True)
        value = copy.deepcopy(self.info())
        value["status"]["conditions"][1]["status"] = True
        runtime_assets.check_modern_containerd_info(value, network_ready=True)

    def test_runtime_version_must_be_the_exact_selected_cri_server(self):
        """Reject version drift, duplicate output and missing native version fields."""
        lines = ["Version:  0.1.0", "RuntimeName:  containerd",
                 "RuntimeVersion:  v2.3.6", "RuntimeApiVersion:  v1"]
        runtime_assets.check_modern_cri_version(lines)
        for invalid in (lines[:-1], [*lines, lines[-1]],
                        [line.replace("v2.3.6", "v1.7.27") for line in lines]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                runtime_assets.check_modern_cri_version(invalid)

    def test_rendered_v4_configuration_binds_pause_and_only_the_owned_registry(self):
        """Render the actual templates and reject drift in configured intent."""
        root = Path(__file__).resolve().parents[2]
        templates = root / "roles/resource_manager/modern_containerd/templates"
        authority = "127.0.0.1:55023"
        pause = authority + "/pause@sha256:" + "a" * 64
        variables = {"rm_modern_containerd_registry_authority": authority,
                     "rm_modern_containerd_pause_image": pause}
        config = Template((templates / "config.toml.j2").read_text()).render(**variables)
        hosts = Template((templates / "hosts.toml.j2").read_text()).render(**variables)
        self.assertTrue(config.startswith("version = 4\n"))
        runtime_assets.check_modern_containerd_files(config, config, hosts, authority, pause)
        for args in (
            (config.replace("version = 4", "version = 3"), config, hosts),
            (config, config.replace("version = 4", "version = 3"), hosts),
            (config.replace(pause, "registry.k8s.io/pause:3.10.2"), config, hosts),
            (config, config.replace("SystemdCgroup = true", "SystemdCgroup = false"), hosts),
            (config, config, hosts.replace(authority, "127.0.0.1:5000")),
            (config, config, hosts.replace("['pull', 'resolve']", "['pull', 'resolve', 'push']")),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                runtime_assets.check_modern_containerd_files(*args, authority, pause)
