"""QEMU base recipe identity and invalidation on input changes."""

import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

from infrastructure.qemu import qemu as qemu_module
from input.configuration.descriptor_discovery import ModuleDescriptor, ModuleKind
from input.configuration.resolved_experiment import ModuleSelection, Selector, freeze
from tests.unit.image_fixtures import base_config, base_machine


_REPO = pathlib.Path(__file__).resolve().parents[2]
_COMMON_PLAYBOOK = "playbooks/infrastructure/common_base_install.yml"
_NETPERF_TASKS = "roles/infrastructure/netperf/tasks/main.yml"
_NETPERF_DEFAULTS = "roles/infrastructure/netperf/defaults/main.yml"
_MANDATORY_SOURCES = (_COMMON_PLAYBOOK, _NETPERF_TASKS, _NETPERF_DEFAULTS)


def _copy_recipe_sources(repo, *sources):
    for relative in sources:
        source, target = _REPO / relative, repo / relative
        if source.is_dir():
            shutil.copytree(source, target)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)


class QemuRecipeFingerprintTests(unittest.TestCase):
    RAW_BASE = "base0_matthijs"

    def _fixture(self, directory, mahimahi=False):
        root = pathlib.Path(directory)
        repo = root / "repo"
        _copy_recipe_sources(
            repo, _COMMON_PLAYBOOK, "roles/infrastructure/netperf",
            "roles/infrastructure/mahimahi",
            "playbooks/infrastructure/qemu_prepare_replay_source.yml",
        )
        workspace = root / "workspace"
        config = base_config(str(workspace))
        config["base"] = str(repo)
        config["qemu_base_recipes"] = {
            self.RAW_BASE: qemu_module.BaseRecipe(
                (_COMMON_PLAYBOOK,), {"continuum_enable_mahimahi": mahimahi},
            ),
        }
        images = workspace / ".continuum/images"
        images.mkdir(parents=True)
        (images / (self.RAW_BASE + ".qcow2")).write_bytes(b"unchanged qcow2")
        return config, repo

    def _publish(self, config, raw_name=None):
        raw_name = raw_name or self.RAW_BASE
        images = pathlib.Path(config["infrastructure"]["base_path"]) / ".continuum/images"
        image = images / (raw_name + ".qcow2")
        if not image.exists():
            image.write_bytes(b"unchanged qcow2")
        qemu_module._write_base_image_metadata(config, [], raw_name)

    def _reason(self, config, raw_name=None):
        return qemu_module._base_image_cache_invalid_reason(config, [], raw_name or self.RAW_BASE)

    def _replace_recipe_variables(self, config, raw_name, **variables):
        recipes = config["qemu_base_recipes"]
        previous = recipes[raw_name]
        recipes[raw_name] = qemu_module.BaseRecipe(
            previous.playbooks, {**previous.variables, **variables},
        )

    def _software_recipe(self, config, repo, name, **variables):
        if name == "kubeedge":
            playbook = "playbooks/resource_manager/kubeedge_base_install.yml"
            roles = ("kubeedge_prereqs", "docker_setup")
            containerd_config = "resource_manager/kubernetes/cloud/config.toml"
        else:
            playbook = "playbooks/resource_manager/k8s_base_install.yml"
            roles = ("k8s_prereqs", "mosquitto", "k8s_binary_override")
            containerd_config = f"resource_manager/{name}/cloud/config.toml"
        _copy_recipe_sources(
            repo, playbook, containerd_config, "roles/resource_manager/containerd_setup",
            *(f"roles/resource_manager/{role}" for role in roles),
        )
        values = {
            "continuum_repo_root": str(repo),
            "continuum_resource_manager_type": name,
            "registry_ip": "127.0.0.1:5000",
            "continuum_k8s_package_version": "1.27.0-2.1",
            "kubeversion_major": "v1.27",
            **variables,
        }
        raw_name = f"base_cloud_{name}_np1_mm0_0_matthijs"
        config["canonical_orchestrator"] = ModuleSelection(
            name, ModuleDescriptor(ModuleKind.SOFTWARE, name, software_role="orchestrator"),
            Selector("cloud", ()), (1,), freeze({}), freeze({}),
        )
        config["domains"] = {
            "software": {"modules": [{"id": name, "type": name, "config": {}}]},
        }
        config["qemu_base_recipes"][raw_name] = qemu_module.BaseRecipe(
            (playbook, _COMMON_PLAYBOOK), values,
        )
        return raw_name, repo / containerd_config

    def test_included_kubeedge_container_role_changes_invalidate(self):
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            raw_name, _source = self._software_recipe(config, repo, "kubeedge")
            self._publish(config, raw_name)
            task = repo / "roles/resource_manager/docker_setup/tasks/main.yml"
            task.write_text("---\n- debug: {msg: changed}\n", encoding="utf-8")
            self.assertEqual(
                self._reason(config, raw_name), "metadata base_install_fingerprints mismatch",
            )

    def test_actual_copied_containerd_config_changes_invalidate(self):
        for name in ("kubernetes", "kubeedge"):
            with self.subTest(stack=name), tempfile.TemporaryDirectory() as directory:
                config, repo = self._fixture(directory)
                raw_name, source = self._software_recipe(config, repo, name)
                self._publish(config, raw_name)
                source.write_text('registry = "changed"\n', encoding="utf-8")
                self.assertEqual(
                    self._reason(config, raw_name), "metadata base_install_fingerprints mismatch",
                )

    def test_baked_registry_endpoint_change_invalidates(self):
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            raw_name, _source = self._software_recipe(config, repo, "kubernetes")
            self._publish(config, raw_name)
            self._replace_recipe_variables(config, raw_name, registry_ip="127.0.0.1:5001")
            self.assertEqual(self._reason(config, raw_name), "metadata base_recipe_inputs mismatch")

    def test_instrumented_binary_source_content_change_invalidates(self):
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            source = pathlib.Path(directory) / "instrumented.tar.gz"
            source.write_bytes(b"original instrumented binaries")
            raw_name, _source = self._software_recipe(
                config, repo, "kubecontrol", continuum_install_binary_override=True,
                rm_k8s_binary_override_tarball_path=str(source),
            )
            self._publish(config, raw_name)
            source.write_bytes(b"changed instrumented binaries")
            self.assertEqual(
                self._reason(config, raw_name), "metadata base_install_fingerprints mismatch",
            )

    def test_instrumented_binary_version_selection_change_invalidates(self):
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            original = pathlib.Path(directory) / "v1270.tar.gz"
            replacement = pathlib.Path(directory) / "v1260.tar.gz"
            original.write_bytes(b"same binary content")
            replacement.write_bytes(original.read_bytes())
            raw_name, _source = self._software_recipe(
                config, repo, "kubecontrol", continuum_install_binary_override=True,
                rm_k8s_binary_override_tarball_path=str(original),
            )
            self._publish(config, raw_name)
            self._replace_recipe_variables(
                config, raw_name, rm_k8s_binary_override_tarball_path=str(replacement),
            )
            self.assertEqual(
                self._reason(config, raw_name), "metadata base_install_fingerprints mismatch",
            )

    def test_required_copied_input_failure_precedes_owner_cache_operations(self):
        for name in ("kubernetes", "kubecontrol"):
            with self.subTest(stack=name), tempfile.TemporaryDirectory() as directory:
                config, repo = self._fixture(directory)
                if name == "kubecontrol":
                    missing = pathlib.Path(directory) / "missing-baked-input.tar.gz"
                    raw_name, _source = self._software_recipe(
                        config, repo, name, continuum_install_binary_override=True,
                        rm_k8s_binary_override_tarball_path=str(missing),
                    )
                else:
                    raw_name, missing = self._software_recipe(config, repo, name)
                    missing.unlink()
                machine = base_machine(raw_base_name=raw_name)
                with self.assertRaisesRegex(RuntimeError, missing.name):
                    qemu_module._select_base_image_rebuilds(config, [machine])
                machine.process.assert_not_called()

    def test_kubeedge_configured_repository_version_change_invalidates(self):
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            raw_name, _source = self._software_recipe(config, repo, "kubeedge")
            self._publish(config, raw_name)
            self._replace_recipe_variables(config, raw_name, kubeversion_major="v1.26")
            self.assertEqual(self._reason(config, raw_name), "metadata base_recipe_inputs mismatch")

    def test_stock_kubernetes_package_version_change_invalidates(self):
        """Stock package pins distinguish otherwise identical Kubernetes bases."""
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            raw_name, _source = self._software_recipe(config, repo, "kubernetes")
            self._publish(config, raw_name)
            self._replace_recipe_variables(
                config, raw_name, continuum_k8s_package_version="1.27.1-1.1",
            )
            self.assertEqual(self._reason(config, raw_name), "metadata base_recipe_inputs mismatch")

    def test_generic_base_does_not_require_inactive_instrumented_tarball(self):
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            self._software_recipe(
                config, repo, "kubecontrol", continuum_install_binary_override=True,
                rm_k8s_binary_override_tarball_path=str(repo / "missing.tar.gz"),
            )
            metadata = qemu_module._expected_base_image_metadata(config, [], self.RAW_BASE)
            self.assertFalse(any(
                "k8s_binary_override" in entry["path"]
                for entry in metadata["base_install_fingerprints"]
            ))

    def test_common_and_netperf_source_changes_invalidate(self):
        for relative in _MANDATORY_SOURCES:
            with self.subTest(path=relative), tempfile.TemporaryDirectory() as directory:
                config, repo = self._fixture(directory)
                self._publish(config)
                path = repo / relative
                path.write_text(path.read_text(encoding="utf-8") + "# recipe changed\n",
                                encoding="utf-8")
                self.assertEqual(
                    self._reason(config), "metadata base_install_fingerprints mismatch",
                )

    def test_changed_mahimahi_role_fails_before_any_owner_cache_operation(self):
        """Reject altered installation sources before touching a cached base."""
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory, mahimahi=True)
            path = repo / "roles/infrastructure/mahimahi/defaults/main.yml"
            path.write_text("---\nmahimahi_repo_version: changed\n", encoding="utf-8")
            machine = base_machine(raw_base_name=self.RAW_BASE)
            with self.assertRaisesRegex(ValueError, "Mahimahi source differs from reviewed bytes"):
                qemu_module._select_base_image_rebuilds(config, [machine])
            machine.process.assert_not_called()

    def test_disabled_mahimahi_changes_do_not_invalidate(self):
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            self._publish(config)
            path = repo / "roles/infrastructure/mahimahi/tasks/main.yml"
            path.write_text("---\n- debug: {msg: changed}\n", encoding="utf-8")
            self.assertIsNone(self._reason(config))

    def test_generic_infra_base_mahimahi_toggle_invalidates(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _repo = self._fixture(directory)
            self._publish(config)
            self._replace_recipe_variables(config, self.RAW_BASE, continuum_enable_mahimahi=True)
            self.assertEqual(self._reason(config), "metadata base_install_fingerprints mismatch")

    def test_mahimahi_copied_source_changes_invalidate_but_git_metadata_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _repo = self._fixture(directory, mahimahi=True)
            source = pathlib.Path(directory) / "workspace/.continuum/mahimahi/repo"
            (source / ".git").mkdir(parents=True)
            (source / "main.cc").write_text("original source", encoding="utf-8")
            (source / ".git/HEAD").write_text("original Git metadata", encoding="utf-8")
            self._publish(config)
            (source / ".git/HEAD").write_text("changed Git metadata", encoding="utf-8")
            self.assertIsNone(self._reason(config))
            (source / "main.cc").write_text("changed source", encoding="utf-8")
            self.assertIsNotNone(self._reason(config))

    def test_controller_timezone_change_invalidates(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _repo = self._fixture(directory)
            with mock.patch.object(
                qemu_module.os, "readlink", return_value="/usr/share/zoneinfo/UTC",
            ):
                self._publish(config)
            with mock.patch.object(
                qemu_module.os, "readlink", return_value="/usr/share/zoneinfo/Europe/Amsterdam",
            ):
                self.assertEqual(self._reason(config), "metadata base_recipe_inputs mismatch")

    def test_mahimahi_git_file_is_not_copied_into_the_guest(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _repo = self._fixture(directory, mahimahi=True)
            source = pathlib.Path(directory) / "workspace/.continuum/mahimahi/repo"
            source.mkdir(parents=True)
            (source / ".git").write_text("gitdir: original", encoding="utf-8")
            (source / "main.cc").write_text("source", encoding="utf-8")
            self._publish(config)
            (source / ".git").write_text("gitdir: changed", encoding="utf-8")
            self.assertIsNone(self._reason(config))

    def test_timezone_failure_precedes_any_owner_cache_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _repo = self._fixture(directory)
            machine = base_machine(raw_base_name=self.RAW_BASE)
            with mock.patch.object(qemu_module.os, "readlink", side_effect=OSError("injected")):
                with self.assertRaisesRegex(RuntimeError, "/etc/localtime"):
                    qemu_module._select_base_image_rebuilds(config, [machine])
            machine.process.assert_not_called()

    def test_missing_mandatory_recipe_fails_before_any_owner_cache_operation(self):
        for relative in _MANDATORY_SOURCES:
            with self.subTest(path=relative), tempfile.TemporaryDirectory() as directory:
                config, repo = self._fixture(directory)
                (repo / relative).unlink()
                machine = base_machine(raw_base_name=self.RAW_BASE)
                with self.assertRaisesRegex((RuntimeError, ValueError), relative):
                    qemu_module._select_base_image_rebuilds(config, [machine])
                machine.process.assert_not_called()

    def test_malformed_mandatory_recipe_fails_before_any_owner_cache_operation(self):
        for relative, shape_error in (
            (_COMMON_PLAYBOOK, "Invalid base play"),
            (_NETPERF_TASKS, _NETPERF_TASKS),
            (_NETPERF_DEFAULTS, "Base source variables must be a mapping"),
        ):
            for content, reason in (
                ("not a recipe\n", shape_error),
                ("---\n- invalid: [\n", relative),
                ("---\n- not-an-Ansible-task\n", shape_error),
            ):
                with (
                    self.subTest(path=relative, content=content),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    config, repo = self._fixture(directory)
                    (repo / relative).write_text(content, encoding="utf-8")
                    machine = base_machine(raw_base_name=self.RAW_BASE)
                    with self.assertRaisesRegex((RuntimeError, ValueError), reason):
                        qemu_module._select_base_image_rebuilds(config, [machine])
                    machine.process.assert_not_called()

    def test_unresolved_required_role_fails_before_any_owner_cache_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            config, repo = self._fixture(directory)
            role = repo / "roles/infrastructure/netperf"
            role.rename(repo / "netperf-not-on-role-path")
            machine = base_machine(raw_base_name=self.RAW_BASE)
            with self.assertRaisesRegex(ValueError, "Missing base role: netperf"):
                qemu_module._select_base_image_rebuilds(config, [machine])
            machine.process.assert_not_called()

    def test_unrelated_benchmark_parameters_do_not_invalidate(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _repo = self._fixture(directory)
            self._publish(config)
            config["benchmark"] = {"frequency": 50, "duration": 300}
            self.assertIsNone(self._reason(config))
