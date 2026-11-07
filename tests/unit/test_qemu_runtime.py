"""Offline coverage of the local canonical QEMU runtime boundary."""

from dataclasses import replace
from contextlib import contextmanager
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import pwd
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from uuid import UUID
from xml.etree import ElementTree

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_experiment import (
    Infrastructure, ModuleSelection, Network, ProviderSelection, ResolvedExperiment,
    Resource, Run, Selector, VmSpec, freeze,
)
from input.configuration.resolved_lock import prepare_lock, write_lock
from modules.benchmarks.image_classification.descriptor import DESCRIPTOR as BENCHMARK
from modules.infrastructure.qemu import runtime
from modules.infrastructure.qemu.python_bootstrap import cache_identity
from modules.infrastructure.qemu.deployment_state import record_infrastructure, write_state
from modules.infrastructure.qemu.descriptor import DESCRIPTOR
from modules.infrastructure.qemu.placement import HostCapacity
from modules.software.endpoint_runtime.descriptor import DESCRIPTOR as ENDPOINT
from modules.software.kubernetes.descriptor import DESCRIPTOR as KUBERNETES
from modules.software.observability.descriptor import DESCRIPTOR as OBSERVABILITY


_COMMON = "playbooks/infrastructure/common_base_install.yml"


def _recipe(playbooks, variables):
    if playbooks and _COMMON not in playbooks:
        playbooks = (*playbooks, _COMMON)
    return runtime.qemu.BaseRecipe(playbooks, {**cache_identity(), **variables})


def _experiment(base_path):
    resources = (
        Resource(1, "controller", "cloud", 0, VmSpec(2, 2.0, 1.0, 0.0, 0.0),
                 freeze({"role": "controller"})),
        Resource(2, "worker", "cloud", 0, VmSpec(3, 3.0, 0.5, 1.25, 0.0), freeze({})),
    )
    return ResolvedExperiment(
        Run(("infrastructure",), "missing", False, None),
        Infrastructure((), resources, Network(False, "", freeze({}))),
        ProviderSelection(DESCRIPTOR, freeze({
            "base_path": str(base_path), "cpu_pin": False, "delete_on_exit": True,
            "external_physical_machines": [], "netperf": False,
            "ip": {"prefix": "192.168", "middle": 100, "middle_base": 90},
        })),
        (), None, (), (),
    )


class QemuRuntimeTests(unittest.TestCase):
    def test_endpoint_only_request_has_no_cloud_base_or_orchestrator(self):
        from tests.unit import test_pilot_execution as coordinator_fixture
        fixture = coordinator_fixture.PilotExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.ordinary_endpoint("docker.io/library/busybox@sha256:" + "a" * 64)
        experiment = fixture.experiment
        recipes = fixture.recipes()
        with patch.object(runtime, "admit_hosts") as admit:
            selected = runtime.validate_request(experiment, base_recipes=recipes)
        admit.assert_not_called()
        self.assertEqual(set(selected), {"endpoint"})
        launch = runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),), repo_root=Path("/source"),
            username="operator", base_recipes=recipes,
        )
        self.assertEqual(len(launch.guests), 1)
        self.assertEqual(launch.owner.cloud_controller_names + launch.owner.cloud_names, [])
        name, = launch.owner.base_names
        self.assertTrue(name.startswith("base_endpoint_"))
        self.assertEqual(set(launch.config["qemu_base_recipes"]), {name})
        self.assertEqual(launch.config["domains"]["software"]["modules"][0]["type"], "none")
        self.assertEqual(len(launch.addresses), 2)

    def test_public_request_rejection_never_probes_hosts(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        recipe = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
        invalid = replace(experiment, provider=replace(experiment.provider, config=freeze({
            **experiment.provider.config, "cpu_pin": True,
        })))
        with patch.object(runtime, "admit_hosts") as admit:
            with self.assertRaisesRegex(ValueError, "local unpinned"):
                runtime.validate_request(invalid, base_recipes={"k8s": recipe})
            with self.assertRaisesRegex(ValueError, "must use"):
                runtime.validate_request(experiment, base_recipes={
                    "k8s": runtime.qemu.BaseRecipe(("unreviewed.yml",), cache_identity()),
                })
        admit.assert_not_called()

    """Check pure planning and the boundary around host effects."""

    def test_deploy_keeps_guard_across_phase_and_exact_failure_teardown(self):
        """Use the original verified identities when the phase body fails."""
        launch = _phase_launch()
        qemu = runtime.qemu
        installer = Mock()
        events = []
        domains = _bound_fixture(launch)
        baseline = frozenset({"protected"})

        @contextmanager
        def guard():
            events.append("lock")
            try:
                yield
            finally:
                events.append("unlock")

        def destroy(_config, _owner, bound):
            self.assertEqual(bound, domains)
            events.append("destroy")
            raise RuntimeError("teardown failure")

        with (
            patch.object(runtime, "inspect", return_value=baseline),
            patch.object(runtime, "account_guard", side_effect=guard),
            patch.object(runtime, "_create_workspace"),
            patch.object(qemu, "start", side_effect=lambda *_a, **_k: events.append("start"))
            as start,
            patch.object(qemu, "bind_new_domains", return_value=(domains, ())) as bind,
            patch.object(runtime, "_verify_guest_ssh"),
            patch.object(qemu, "destroy_bound_domains", side_effect=destroy),
            patch.object(qemu, "scrub_unattached_seeds"),
        ):
            with self.assertLogs(level="ERROR"):
                with self.assertRaisesRegex(RuntimeError, "phase failure"):
                    with runtime.deploy(launch, base_installer=installer, **_deployment_options(launch)) as live:
                        events.append("phase")
                        self.assertEqual(live.bindings[0].uuid, domains[0].uuid)
                        self.assertEqual(live.allocations[0].vm_id, 1)
                        self.assertEqual(live.owners[0].workspace, Path("/allocation"))
                        self.assertEqual(live.ssh_key, Path(launch.config["ssh_key"]))
                        self.assertEqual(live.known_hosts, Path(launch.config["ssh_known_hosts_file"]))
                        raise RuntimeError("phase failure")
        self.assertEqual(events, ["lock", "start", "phase", "destroy", "unlock"])
        self.assertEqual(bind.call_count, 2)
        self.assertIs(start.call_args.kwargs["base_installer"], installer)

    def test_changed_binding_during_ssh_never_reaches_phase_or_targets_replacement(self):
        """Rollback stays pinned to the initial identities when a domain changes."""
        launch = _phase_launch()
        domains = _bound_fixture(launch)
        replacement = (replace(domains[0], uuid="replacement"), *domains[1:])
        with (
            patch.object(runtime, "inspect", return_value=frozenset()),
            patch.object(runtime, "account_guard"),
            patch.object(runtime, "_create_workspace"),
            patch.object(runtime.qemu, "start"),
            patch.object(runtime.qemu, "bind_new_domains",
                         side_effect=[(domains, ()), (replacement, ())]),
            patch.object(runtime, "_verify_guest_ssh"),
            patch.object(runtime.qemu, "destroy_bound_domains") as destroy,
            patch.object(runtime.qemu, "scrub_unattached_seeds"),
        ):
            with self.assertRaisesRegex(RuntimeError, "bindings changed during pinned SSH"):
                with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)):
                    self.fail("changed bindings admitted")
        destroy.assert_called_once_with(launch.config, launch.owner, domains)

    def test_deploy_success_retains_or_destroys_exact_domains_as_requested(self):
        """Teardown runs after the phase body and only when configured."""
        for delete in (False, True):
            with self.subTest(delete=delete):
                launch = _phase_launch()
                launch.config["infrastructure"]["delete"] = delete
                domains = _bound_fixture(launch)
                with (
                    patch.object(runtime, "inspect", return_value=frozenset()),
                    patch.object(runtime, "account_guard"),
                    patch.object(runtime, "_create_workspace"),
                    patch.object(runtime.qemu, "start"),
                    patch.object(runtime.qemu, "bind_new_domains", return_value=(domains, ())),
                    patch.object(runtime, "_verify_guest_ssh") as ssh,
                    patch.object(runtime.qemu, "destroy_bound_domains") as destroy,
                    patch.object(runtime.qemu, "scrub_unattached_seeds") as scrub,
                ):
                    with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)):
                        destroy.assert_not_called()
                        scrub.assert_not_called()
                    if delete:
                        destroy.assert_called_once_with(launch.config, launch.owner, domains)
                        scrub.assert_called_once_with(launch.config, launch.owner)
                    else:
                        destroy.assert_not_called()
                        scrub.assert_not_called()
                    self.assertEqual(ssh.call_count, 1 if delete else 2)

    def test_retained_producer_rechecks_exact_domains_after_publication(self):
        for drift in ("disappeared", "swapped"):
            with self.subTest(drift=drift):
                launch = _phase_launch()
                launch.config["infrastructure"]["delete"] = False
                domains = _bound_fixture(launch)
                changed = () if drift == "disappeared" else (
                    replace(domains[0], uuid=str(UUID(int=999))), *domains[1:],
                )
                with (
                    patch.object(runtime, "inspect", return_value=frozenset()),
                    patch.object(runtime, "account_guard"),
                    patch.object(runtime, "_create_workspace"),
                    patch.object(runtime.qemu, "start"),
                    patch.object(runtime.qemu, "bind_new_domains", side_effect=[
                        (domains, ()), (domains, ()), (changed, ()),
                    ]),
                    patch.object(runtime, "_verify_guest_ssh"),
                    patch.object(runtime.qemu, "destroy_bound_domains") as destroy,
                    patch.object(runtime.qemu, "scrub_unattached_seeds"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "bindings changed"):
                        with runtime.deploy(
                            launch, base_installer=Mock(), **_deployment_options(launch),
                        ):
                            pass  # Successful publication cannot authorize changed identities.
                destroy.assert_called_once_with(launch.config, launch.owner, domains)

    def test_partial_requested_teardown_scrubs_and_preserves_destroy_failure(self):
        """Secondary scrub failure must not replace the exact teardown error."""
        launch = _phase_launch()
        domains = _bound_fixture(launch)
        with (
            patch.object(runtime, "inspect", return_value=frozenset()),
            patch.object(runtime, "account_guard"),
            patch.object(runtime, "_create_workspace"),
            patch.object(runtime.qemu, "start"),
            patch.object(runtime.qemu, "bind_new_domains", return_value=(domains, ())),
            patch.object(runtime, "_verify_guest_ssh"),
            patch.object(runtime.qemu, "destroy_bound_domains",
                         side_effect=RuntimeError("destroy failed")) as destroy,
            patch.object(runtime.qemu, "scrub_unattached_seeds",
                         side_effect=RuntimeError("scrub failed")) as scrub,
        ):
            with self.assertLogs(level="ERROR") as messages:
                with self.assertRaisesRegex(RuntimeError, "destroy failed"):
                    with runtime.deploy(launch, base_installer=Mock(), **_deployment_options(launch)):
                        pass
        destroy.assert_called_once_with(launch.config, launch.owner, domains)
        scrub.assert_called_once_with(launch.config, launch.owner)
        self.assertIn("scrub failed", " ".join(messages.output))

    def test_deploy_requires_scoped_installer_before_inspecting_host(self):
        """No recipe may fall back to the old inventory-wide installer."""
        launch = _phase_launch()
        with patch.object(runtime, "inspect") as inspect:
            with self.assertRaisesRegex(ValueError, "scoped base installer"):
                with runtime.deploy(launch, **_deployment_options(launch)):
                    self.fail("incomplete recipe admitted")
        inspect.assert_not_called()

    def test_guest_host_key_mismatch_fails_without_retry_or_secret_output(self):
        """A different host key cannot be learned during guest verification."""
        launch = runtime.plan(
            _experiment(Path("/allocation")), (HostCapacity("local", (3, 11)),),
            repo_root=Path("/source"), username="operator",
        )
        guest = launch.guests[0]
        launch.config["ssh_pinned_host_keys"] = True
        with (
            patch.object(launch.owner, "process", return_value=[
                (["untrusted output"], ["REMOTE HOST IDENTIFICATION HAS CHANGED!"]),
            ]) as process,
            patch.object(runtime.qemu.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "Cannot verify pinned QEMU guest identity"):
                runtime.qemu.verify_pinned_guest(
                    launch.config, launch.owner, guest.name, guest.ip,
                    deadline=runtime.time.monotonic() + 5,
                )
        process.assert_called_once()
        sleep.assert_not_called()

    def test_stopped_base_seed_retirement_keeps_only_workload_pins(self):
        """A stopped base key is never trusted during workload startup."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(directory), username="operator")
            owner = launch.owner
            name = owner.base_names[0]
            paths = runtime.qemu._base_image_paths(launch.config, name)
            trust = Path(launch.config["ssh_known_hosts_file"])
            seed = Path(paths["cloud_init"])
            trust.parent.mkdir(parents=True)
            seed.parent.mkdir()
            seed.touch()
            trust.write_text(
                f"{owner.base_ips[0]} ssh-ed25519 temporary\n"
                f"{launch.guests[0].ip} ssh-ed25519 workload\n", encoding="ascii",
            )
            runtime.qemu._retire_base_seeds(launch.config, [(owner, name, name, "missing")])
            self.assertFalse(seed.exists())
            self.assertEqual(trust.read_text(encoding="ascii"),
                             f"{launch.guests[0].ip} ssh-ed25519 workload\n")
            self.assertEqual(trust.stat().st_mode & 0o777, 0o600)

    def test_cached_base_slots_retire_unused_seeds_before_all_or_partial_hits(self):
        """A cached base image is kept, while its unused new seed and trust are retired."""
        for partial_hit in (False, True):
            with self.subTest(partial_hit=partial_hit), tempfile.TemporaryDirectory() as directory:
                base = Path(directory) / "run"
                launch = runtime.plan(
                    _experiment(base), (HostCapacity("local", (3, 11)),),
                    repo_root=Path(directory), username="operator",
                )
                config, owner = launch.config, launch.owner
                config["ssh_pinned_host_keys"] = True
                cached = owner.base_names[0]
                if partial_hit:
                    owner.base_names.append("base1_operator")
                    owner.base_ips.append("192.168.90.3")
                    config["qemu_base_recipes"] = dict(config["qemu_base_recipes"])
                    config["qemu_base_recipes"]["base1_operator"] = _recipe((), {})
                files, trust = _fixture_seed_files(launch, owner.base_names)
                paths = runtime.qemu._base_image_paths(config, cached)
                Path(paths["image"]).parent.mkdir()
                Path(paths["image"]).touch()
                Path(paths["cloud_init"]).touch()
                runner = Mock()
                runner.run_playbook.side_effect = RuntimeError("prepare boundary")
                entries = (["base1"], [(owner, "base1_operator", "base1", "missing")])
                with (
                    patch.object(runtime.qemu, "_expected_base_image_metadata", return_value={}),
                    patch.object(runtime.qemu, "_select_base_image_rebuilds",
                                 return_value=entries if partial_hit else ([], [])),
                    patch.object(runtime.qemu, "_domain_uuids", return_value=[]),
                ):
                    if partial_hit:
                        with self.assertRaisesRegex(RuntimeError, "prepare boundary"):
                            runtime.qemu.base_image(config, (owner,), runner=runner)
                    else:
                        runtime.qemu.base_image(config, (owner,), runner=runner)
                self.assertFalse(any(path.exists() for path in files[cached]))
                self.assertNotIn(owner.base_ips[0], trust.read_text(encoding="ascii"))
                self.assertTrue(Path(paths["image"]).is_file())
                self.assertTrue(Path(paths["cloud_init"]).is_file())
                if partial_hit:
                    self.assertTrue(all(path.exists() for path in files["base1_operator"]))
                    self.assertIn(owner.base_ips[1], trust.read_text(encoding="ascii"))

    def test_failure_seed_scrub_leaves_seeds_referenced_by_live_domains(self):
        """Only stopped or never launched domains may lose seed artifacts."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(directory), username="operator")
            live, stopped = launch.guests
            files, trust = _fixture_seed_files(launch, [live.name, stopped.name])
            config, owner = launch.config, launch.owner
            config["ssh_pinned_host_keys"] = True
            seeds = {
                guest.name: Path(runtime.qemu._base_image_paths(config, guest.name)["cloud_init"])
                for guest in launch.guests
            }
            for path in seeds.values():
                path.parent.mkdir(exist_ok=True)
                path.touch()
            with (
                patch.object(runtime.qemu, "_domain_uuids", return_value=["live"]),
                patch.object(runtime.qemu, "_domain_xml",
                             return_value=_domain(live.name, seeds[live.name].parent)),
            ):
                runtime.qemu.scrub_unattached_seeds(config, owner)
                runtime.qemu.scrub_unattached_seeds(config, owner)
            self.assertTrue(seeds[live.name].exists())
            self.assertFalse(seeds[stopped.name].exists())
            self.assertTrue(all(path.exists() for path in files[live.name]))
            self.assertFalse(any(path.exists() for path in files[stopped.name]))
            self.assertIn(live.ip, trust.read_text(encoding="ascii"))
            self.assertNotIn(stopped.ip, trust.read_text(encoding="ascii"))

    def test_base_binding_change_after_ssh_stops_privileged_installer(self):
        """The pinned SSH reply is insufficient when the base UUID changed."""
        qemu = runtime.qemu
        launch = runtime.plan(
            _with_kubernetes(_experiment(Path("/allocation"))),
            (HostCapacity("local", (3, 11)),), repo_root=Path("/source"), username="operator",
            base_recipes={"k8s": _recipe((
                "playbooks/resource_manager/k8s_base_install.yml",
            ), {})},
        )
        config, owner = launch.config, launch.owner
        config["ssh_pinned_host_keys"] = True
        name = owner.base_names[0]
        binding = qemu.BoundDomain("local", "first-uuid", name, ("/first", "/second"))
        changed = replace(binding, uuid="changed-uuid")
        entries = (["base_cloud_kubernetes_np1_mm0"],
                   [(owner, name, "base_cloud_kubernetes_np1_mm0", "missing")])
        installer = Mock(side_effect=RuntimeError("installer unexpectedly reached"))
        with (
            patch.object(qemu, "_expected_base_image_metadata", return_value={}),
            patch.object(qemu, "_select_base_image_rebuilds", return_value=entries),
            patch.object(qemu, "_remove_seed_yaml"),
            patch.object(qemu, "_domain_uuids", return_value=[]),
            patch.object(qemu, "_owner_process",
                         return_value=[(["Domain base created from /domain.xml"], [])]),
            patch.object(qemu, "bind_new_domains",
                         side_effect=[((binding,), ()), ((changed,), ())]),
            patch.object(qemu, "verify_pinned_guest") as verify,
        ):
            with self.assertRaisesRegex(RuntimeError, "base domain bindings changed"):
                qemu.base_image(config, (owner,), runner=Mock(), base_installer=installer)
        verify.assert_called_once()
        installer.assert_not_called()

    def test_base_playbook_cannot_inherit_permissive_ansible_ssh_policy(self):
        """The base install uses the same strict trust file as direct guest SSH."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(directory), username="operator")
            config = launch.config
            config["ssh_pinned_host_keys"] = True
            Path(config["tmp_dir"]).mkdir(parents=True)
            ansible = runtime.qemu.ansible
            with patch.dict(os.environ, {
                "ANSIBLE_HOST_KEY_CHECKING": "False",
                "ANSIBLE_SSH_ARGS": "-o StrictHostKeyChecking=no",
            }):
                runner = ansible.AnsibleRunner(config, (launch.owner,))
                environment = runner._env()
                ansible.create_inventory_vm(config, (launch.owner,), placement_backed=True)
            inventory = (Path(config["tmp_dir"]) / "inventory_vms").read_text(encoding="utf-8")
            self.assertEqual(environment["ANSIBLE_HOST_KEY_CHECKING"], "True")
            self.assertIn("ansible_host_key_checking=True", inventory)
            for text in (environment["ANSIBLE_SSH_ARGS"], inventory):
                self.assertIn("StrictHostKeyChecking=yes", text)
                self.assertIn("IdentityAgent=none", text)
                self.assertIn(config["ssh_known_hosts_file"], text)
                self.assertNotIn("StrictHostKeyChecking=no", text)

    def test_empty_addon_recipe_preserves_stock_base_independently_of_module_order(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        kubernetes, = experiment.software
        addon = replace(kubernetes, id="monitoring", descriptor=OBSERVABILITY, config=freeze({}))
        recipe = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
        kwargs = {"repo_root": Path("/source"), "username": "operator"}
        capacities = (HostCapacity("local", (3, 11)),)
        original = runtime.plan(experiment, capacities, base_recipes={"k8s": recipe}, **kwargs)
        for modules in ((kubernetes, addon), (addon, kubernetes)):
            with self.subTest(order=tuple(module.id for module in modules)):
                actual = runtime.plan(
                    replace(experiment, software=modules), capacities,
                    base_recipes={"k8s": recipe, "monitoring": _recipe((), {})}, **kwargs,
                )
                self.assertEqual(actual.config["qemu_base_recipes"],
                                 original.config["qemu_base_recipes"])

    def test_empty_addon_requires_known_typed_assignment_and_only_core_identity(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        kubernetes, = experiment.software
        addon = replace(kubernetes, id="monitoring", descriptor=OBSERVABILITY, config=freeze({}))
        stock = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
        cases = [
            (replace(addon, assigned_vm_ids=ids), _recipe((), {}))
            for ids in ((), (True,), (99,), (1, 1))
        ]
        cases.extend((addon, recipe) for recipe in (
            _recipe((), {"extra": "value"}),
            _recipe((), {"continuum_guest_python_wrapper_mode": True}),
            _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {}),
            runtime.qemu.BaseRecipe((), {}),
        ))
        cases.append((replace(addon, descriptor=replace(OBSERVABILITY, software_role="orchestrator")),
                      _recipe((), {})))
        for selected, recipe in cases:
            with self.subTest(ids=selected.assigned_vm_ids, recipe=recipe):
                with self.assertRaises(ValueError):
                    runtime.plan(
                        replace(experiment, software=(kubernetes, selected)),
                        (HostCapacity("local", (3, 11)),), repo_root=Path("/source"),
                        username="operator", base_recipes={"k8s": stock, "monitoring": recipe},
                    )

    def test_base_recipe_is_complete_and_bound_to_concrete_slot(self):
        """Canonical software cannot inherit a broad or missing legacy recipe."""
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        recipe = _recipe(
            ("playbooks/resource_manager/k8s_base_install.yml",),
            {"continuum_kubeversion": "1.27.0"},
        )
        capacities = (HostCapacity("local", (3, 11)),)
        kwargs = {"repo_root": Path("/source"), "username": "operator"}
        with self.assertRaisesRegex(ValueError, "base recipes"):
            runtime.plan(experiment, capacities, **kwargs)
        with self.assertRaisesRegex(ValueError, "entire cloud tier"):
            runtime.plan(_with_kubernetes(experiment, (1,)), capacities,
                         base_recipes={"k8s": recipe}, **kwargs)
        launch = runtime.plan(experiment, capacities, base_recipes={"k8s": recipe}, **kwargs)
        slots = launch.config["qemu_base_recipes"]
        self.assertEqual(list(slots), ["base_cloud_kubernetes_np1_mm0_0_operator"])
        bound = slots[launch.owner.base_names[0]]
        self.assertEqual(bound.playbooks, recipe.playbooks)
        self.assertEqual(bound.variables["continuum_kubeversion"], "1.27.0")
        self.assertEqual(bound.variables["continuum_resource_manager_type"], "kubernetes")
        self.assertEqual({key: bound.variables[key] for key in cache_identity()}, cache_identity())
        with patch.object(runtime, "inspect") as inspect:
            with self.assertRaisesRegex(ValueError, "scoped base installer"):
                runtime.run(launch, bridge="br0", gateway="192.168.0.1",
                            reserved_ips=launch.addresses, libvirt_uid=999)
        inspect.assert_not_called()

    def test_python_recipe_identity_accepts_only_all_exact_core_pins(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        identity = dict(cache_identity())
        for key, value in identity.items():
            variables = {**identity, key: value + 1 if isinstance(value, int) else "0" * 64}
            recipe = _recipe(
                ("playbooks/resource_manager/k8s_base_install.yml",), variables,
            )
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Python"):
                runtime._select_recipes(experiment, {"k8s": recipe})

    def test_recipe_rejects_missing_common_or_python_pins(self):
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        stock = "playbooks/resource_manager/k8s_base_install.yml"
        for playbooks in ((stock,), (_COMMON, stock), (stock, _COMMON, _COMMON)):
            with self.subTest(playbooks=playbooks), self.assertRaisesRegex(
                ValueError, "must use|ordered unique tuple",
            ):
                runtime._select_recipes(experiment, {
                    "k8s": runtime.qemu.BaseRecipe(playbooks, cache_identity()),
                })
        for omitted in (None, *cache_identity()):
            pins = {key: value for key, value in cache_identity().items() if key != omitted}
            if omitted is None:
                pins = {}
            with self.subTest(omitted=omitted), self.assertRaisesRegex(ValueError, "Python"):
                runtime._select_recipes(experiment, {
                    "k8s": runtime.qemu.BaseRecipe((stock, _COMMON), pins),
                })

    def test_canonical_base_metadata_hashes_the_same_recipe_passed_to_installer(self):
        """Cache receipt and exact slot callback consume the same reviewed recipe."""
        root = Path(__file__).resolve().parents[2]
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        playbooks = ("playbooks/resource_manager/k8s_base_install.yml", _COMMON)
        recipe = _recipe(playbooks, {"continuum_kubeversion": "1.27.0"})
        launch = runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),), repo_root=root,
            username="operator", base_recipes={"k8s": recipe},
        )
        qemu = runtime.qemu
        owner = launch.owner
        name = owner.base_names[0]
        with patch.object(qemu, "_base_install_playbooks_for_base_names",
                          side_effect=AssertionError("legacy recipe fallback")):
            before = qemu._expected_base_image_metadata(
                launch.config, (owner,), name, timezone="Etc/UTC",
            )
            for key, value in cache_identity().items():
                changed_python = dict(launch.config)
                original = launch.config["qemu_base_recipes"][name]
                changed_python["qemu_base_recipes"] = {
                    name: _recipe(playbooks, {
                        **original.variables,
                        key: value + 1 if isinstance(value, int) else "0" * 64,
                    }),
                }
                after_python = qemu._expected_base_image_metadata(
                    changed_python, (owner,), name, timezone="Etc/UTC",
                )
                with self.subTest(identity_key=key):
                    self.assertNotEqual(before["base_recipe_inputs"],
                                        after_python["base_recipe_inputs"])
            changed = dict(launch.config)
            changed["qemu_base_recipes"] = {
                name: _recipe(playbooks, {"continuum_kubeversion": "1.27.1"}),
            }
            after = qemu._expected_base_image_metadata(changed, (owner,), name, timezone="Etc/UTC")
        self.assertEqual(before["base_install_playbooks"], list(playbooks))
        self.assertNotEqual(before["base_recipe_inputs"], after["base_recipe_inputs"])
        self.assertIn({"path": playbooks[0], "sha256": qemu._file_digest(root / playbooks[0])},
                      before["base_install_fingerprints"])
        with patch.object(qemu, "_select_base_image_rebuilds") as select:
            with self.assertRaisesRegex(ValueError, "scoped base installer"):
                qemu.base_image(launch.config, (owner,))
        select.assert_not_called()
        calls = []
        qemu._install_canonical_base_recipes(
            launch.config, [(owner, name, "base_cloud_kubernetes_np1_mm0", "missing")],
            lambda *args: calls.append(args),
        )
        self.assertEqual(calls, [
            (owner, name, owner.base_ips[0], launch.config["qemu_base_recipes"][name]),
        ])

    def test_endpoint_base_does_not_inherit_cloud_recipe(self):
        """Distinct slots retain the reviewed recipe for their own assigned guests."""
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        endpoint = Resource(3, "client", "endpoint", 0, VmSpec(1, 1.0, 1.0, 0.0, 0.0), freeze({}))
        experiment = replace(
            experiment,
            infrastructure=replace(
                experiment.infrastructure, resources=(*experiment.infrastructure.resources, endpoint),
            ),
            software=(*experiment.software, ModuleSelection(
                "endpoint", ENDPOINT, Selector("endpoint", ()), (3,), freeze({}), freeze({}),
            )),
        )
        cloud = "playbooks/resource_manager/k8s_base_install.yml"
        edge_client = "playbooks/resource_manager/endpoint_base_install.yml"
        recipes = {
            "k8s": _recipe((cloud,), {}),
            "endpoint": _recipe((edge_client,), {}),
        }
        launch = runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),), repo_root=Path("/source"),
            username="operator", base_recipes=recipes,
        )
        self.assertEqual(
            {name: recipe.playbooks for name, recipe in launch.config["qemu_base_recipes"].items()},
            {
                "base_cloud_kubernetes_np1_mm0_0_operator": (cloud, _COMMON),
                "base_endpoint_np1_mm0_0_operator": (edge_client, _COMMON),
            },
        )

    def test_stock_recipe_rejects_instrumented_binary_override_before_admission(self):
        """The stock pilot must never access the private binary archive."""
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        recipe = _recipe(
            ("playbooks/resource_manager/k8s_base_install.yml",),
            {"continuum_install_binary_override": True},
        )
        with patch.object(runtime, "admit_hosts") as admit:
            with self.assertRaisesRegex(ValueError, "stock.*binary override"):
                runtime.prepare(experiment, repo_root=Path("/source"),
                                base_recipes={"k8s": recipe})
        admit.assert_not_called()
        with self.assertRaisesRegex(ValueError, "stock.*binary override"):
            runtime.plan(
                experiment, (HostCapacity("local", (3, 11)),),
                repo_root=Path("/source"), username="operator_kubecontrol",
                base_recipes={"k8s": _recipe(recipe.playbooks, {})},
            )

    def test_changed_installer_inputs_prevent_canonical_ready_publication(self):
        """An installer change cannot produce a ready marker for different bytes."""
        qemu = runtime.qemu
        recipe = _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        launch = runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),), repo_root=Path("/source"),
            username="operator", base_recipes={"k8s": recipe},
        )
        owner = launch.owner
        name = owner.base_names[0]
        normalized = "base_cloud_kubernetes_np1_mm0"
        current = {"base_install_fingerprints": [{"sha256": "before"}]}

        def install(*_args):
            current["base_install_fingerprints"] = [{"sha256": "after"}]

        with (
            patch.object(qemu, "_expected_base_image_metadata",
                         side_effect=lambda *_args, **_kwargs: dict(current)),
            patch.object(qemu, "_select_base_image_rebuilds",
                         return_value=([normalized], [(owner, name, normalized, "missing")])),
            patch.object(qemu, "_owner_process",
                         side_effect=[[(["Domain base created from /domain.xml"], [])],
                                      [([], [])]]),
            patch.object(qemu.infrastructure, "add_ssh"),
            patch.object(owner, "process", return_value=[([], [])]),
            patch.object(qemu, "_confirm_base_vms_stopped"),
            patch.object(qemu, "_write_base_image_metadata") as write,
        ):
            with self.assertRaisesRegex(RuntimeError, "base recipe changed.*" + name):
                qemu.base_image(launch.config, (owner,), runner=Mock(), base_installer=install)
        write.assert_not_called()

    def test_plan_passes_exact_specs_without_creating_workspace(self):
        """Carry identities and resources without projecting tier sizing."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            experiment = _experiment(base)
            plan = runtime.plan(experiment, (HostCapacity("local", (3, 11)),),
                                repo_root=Path(directory), username="operator")
            self.assertFalse(base.exists())
        self.assertEqual(tuple(guest.placement.resource for guest in plan.guests),
                         experiment.infrastructure.resources)
        self.assertEqual(plan.addresses, frozenset({"192.168.100.2", "192.168.100.3",
                                                   "192.168.90.2"}))
        self.assertNotIn("cloud_cores", plan.config["infrastructure"])

    def test_global_common_targets_only_residual_rebuilt_raw_bases(self):
        qemu = runtime.qemu
        modern = "base_cloud_kubernetes_operator"
        empty = "base_endpoint_operator"
        legacy = "base_edge_kubeedge_operator"
        cached = "base_cloud_cached_operator"
        owner = Mock(is_local=True, base_names=[modern, empty, legacy, cached],
                     base_ips=["192.168.90.2", "192.168.90.3", "192.168.90.4", "192.168.90.5"])
        entries = [(owner, name, name, "missing") for name in (modern, empty, legacy)]
        for recipes, expected in (
            ({modern: qemu.BaseRecipe(("stock.yml", _COMMON), {}),
              empty: qemu.BaseRecipe((), {}), legacy: qemu.BaseRecipe(("stock.yml",), {})},
             [empty, legacy]),
            ({name: qemu.BaseRecipe(("stock.yml", _COMMON), {})
              for name in owner.base_names}, []),
            (None, [modern, empty, legacy]),
        ):
            config = {"infrastructure": {"base_path": "/allocation"},
                      "ssh_pinned_host_keys": True}
            if recipes is not None:
                config["qemu_base_recipes"] = recipes
            runner = Mock()
            with (
                self.subTest(recipes=recipes),
                patch.object(qemu, "validate_canonical_base_install"),
                patch.object(qemu, "_controller_timezone", return_value="Etc/UTC"),
                patch.object(qemu, "_expected_base_image_metadata", return_value={}),
                patch.object(qemu, "_select_base_image_rebuilds", return_value=(
                    [name for _, name, _, _ in entries], entries,
                )),
                patch.object(qemu, "_remove_seed_yaml"),
                patch.object(qemu, "_retire_seed_trust"),
                patch.object(qemu, "_domain_uuids", return_value=[]),
                patch.object(qemu.orchestration_schema, "base_images_by_host", return_value={}),
                patch.object(qemu, "_owner_process", return_value=[(
                    ["Domain base created from /domain.xml"], [],
                )]),
                patch.object(qemu, "bind_new_domains") as bind,
                patch.object(qemu, "verify_pinned_guest"),
                patch.object(qemu, "_verify_canonical_base_snapshot"),
                patch.object(qemu, "_install_canonical_base_recipes"),
                patch.object(qemu, "_base_install_playbooks_for_base_names", return_value=[]),
                patch.object(qemu, "_verify_base_bindings") as verify,
                patch.object(qemu, "_mahimahi_enabled", return_value=False),
                patch.object(qemu.image_registry, "has_prefetch_requirements",
                             side_effect=RuntimeError("stop after common")),
            ):
                domains = tuple(qemu.BoundDomain("local", f"uuid-{index}", name, ())
                                for index, name in enumerate((modern, empty, legacy)))
                bind.return_value = (domains, ())
                with self.assertRaisesRegex(RuntimeError, "stop after common"):
                    qemu.base_image(config, (owner,), runner=runner, base_installer=Mock())
                verify.assert_called_once_with(config, owner, set(), domains)
            calls = [item for item in runner.run_playbook.call_args_list
                     if item.args[0] == _COMMON]
            self.assertEqual(len(calls), bool(expected))
            if expected:
                self.assertEqual(calls[0].kwargs["extra_vars"], {
                    "continuum_common_base_hosts": ":".join(expected),
                    "continuum_enable_mahimahi": False,
                })

    def test_unqualified_requests_fail_before_host_admission(self):
        """The staged runtime only accepts local, unpinned infrastructure."""
        experiment = _experiment(Path("/allocation"))
        variants = (
            replace(experiment, software=(
                ModuleSelection("k8s", KUBERNETES, Selector("cloud", ()), (1,), freeze({}),
                                freeze({})),
            )),
            replace(experiment, benchmark=ModuleSelection(
                "vision", BENCHMARK, Selector("cloud", ()), (1,), freeze({}), freeze({}),
            )),
            replace(experiment, run=replace(experiment.run, prepare_for_resume=True)),
            replace(experiment, run=replace(experiment.run,
                                            targets=("infrastructure", "software"))),
            replace(experiment, provider=replace(
                experiment.provider, config=freeze(dict(experiment.provider.config) | {
                    "cpu_pin": True,
                })
            )),
        )
        with patch.object(runtime, "admit_hosts") as admit:
            for variant in variants:
                with self.subTest(variant=variant), self.assertRaisesRegex(ValueError, "pilot"):
                    runtime.prepare(variant, repo_root=Path("/source"))
        admit.assert_not_called()

    def test_workspace_rejects_unsafe_ancestors(self):
        """A writable non-sticky ancestor can replace the checked run root."""
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            base = parent / "run"
            parent.chmod(0o777)
            base.mkdir(mode=0o755)
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=parent, username="operator")
            with patch.object(runtime.pwd, "getpwuid") as account:
                account.return_value.pw_name = "operator"
                account.return_value.pw_dir = str(parent)
                with self.assertRaisesRegex(RuntimeError, "untrusted.*ancestor"):
                    runtime._inspect_workspace(launch)

    def test_workspace_grants_traversal_only_to_configured_libvirt_uid(self):
        """Scope the ACL to the newly created private workspace."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=base.parent / "source", username="operator")
            qemu_uid = os.geteuid() + 1
            with patch.object(runtime, "_owner_output") as command:
                runtime._create_workspace(launch, qemu_uid)
            workspace = base / ".continuum"
            self.assertEqual(workspace.stat().st_mode & 0o777, 0o700)
            self.assertTrue((workspace / "images").is_dir())
            self.assertEqual(command.call_args_list, [
                call(launch, ["setfacl", "-k", "--", str(workspace)], timeout_seconds=10),
                call(launch, ["setfacl", "--set", f"u::rwx,u:{qemu_uid}:--x,g::---,m::--x,o::---",
                              "--", str(workspace)], timeout_seconds=10),
            ])

    def test_guard_has_one_stable_inode_and_rejects_contention(self):
        """A second invocation under the account cannot use a different root."""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with runtime.account_guard(home):
                path = home / ".continuum-qemu-account.lock"
                inode = path.stat().st_ino
                with self.assertRaisesRegex(RuntimeError, "account.*active"):
                    with runtime.account_guard(home):
                        self.fail("second lock admitted")
            with runtime.account_guard(home):
                self.assertEqual(path.stat().st_ino, inode)

    def test_run_rechecks_inventory_under_guard_before_workspace_effects(self):
        """A new protected domain invalidates the read-only admission."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            plan = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                repo_root=Path(directory), username="operator")
            with (
                patch.object(runtime, "account_guard") as guard,
                patch.object(runtime, "inspect", side_effect=[{"first"}, {"changed"}]) as inspect,
                patch.object(runtime.qemu, "start") as start,
            ):
                with self.assertRaisesRegex(RuntimeError, "inventory changed"):
                    runtime.run(plan, bridge="br0", gateway="192.168.0.1",
                                reserved_ips=plan.addresses, libvirt_uid=999)
                self.assertEqual(inspect.call_count, 2)
                guard.assert_called_once()
                start.assert_not_called()
                self.assertFalse(base.exists())

    def test_preflight_rejects_occupied_address_and_same_account_reclaim(self):
        """A collision in either namespace stops the read-only admission."""
        launch = runtime.plan(
            _experiment(Path("/allocation")), (HostCapacity("local", (3, 11)),),
            repo_root=Path("/source"), username="operator",
        )
        network = (
            [{"linkinfo": {"info_kind": "bridge"}, "flags": ["UP"]}],
            [{"ifname": "br0", "addr_info": [{"local": "192.168.0.1", "prefixlen": 16}]}],
        )
        occupied = [{"dst": "192.168.90.2", "lladdr": "00:11:22:33:44:55"}]
        with patch.object(runtime, "_inspect_workspace"):
            with patch.object(launch.owner, "process_on_owner", side_effect=[
                [([json.dumps(result)], [])] for result in (*network, occupied)
            ]):
                with self.assertRaisesRegex(RuntimeError, "existing link-layer neighbor"):
                    runtime.inspect(launch, bridge="br0", gateway="192.168.0.1",
                                    reserved_ips=launch.addresses, libvirt_uid=999)

            with patch.object(launch.owner, "process_on_owner", side_effect=[
                [([json.dumps(result)], [])] for result in (*network, [])
            ]):
                with self.assertRaisesRegex(RuntimeError, "cannot verify.*gateway"):
                    runtime.inspect(launch, bridge="br0", gateway="192.168.0.99",
                                    reserved_ips=launch.addresses, libvirt_uid=999)

        with (
            patch.object(runtime.qemu, "_system_virsh", return_value=[
                "<domainCapabilities><domain>kvm</domain><vcpu max='12'/></domainCapabilities>"
            ]),
            patch.object(runtime.qemu, "_cleanup_targets", return_value=(
                set(), [("old-uuid", "cloud7_operator")], {"old-uuid"},
            )),
        ):
            with self.assertRaisesRegex(RuntimeError, "same-account.*cloud7_operator"):
                runtime.qemu.inspect_fresh_start(
                    launch.config, launch.owner, required_vcpus=3,
                )

    def test_partial_launch_rolls_back_bound_domain_only(self):
        """Use observed UUID and exact disks after a failed create."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "run"
            launch = runtime.plan(_experiment(base), (HostCapacity("local", (3, 11)),),
                                  repo_root=Path(directory), username="operator")
            image_path = base / ".continuum" / "images"
            baseline = frozenset({"protected-uuid"})
            good = launch.guests[0].name
            protected = launch.guests[1].name
            identities = ("protected-uuid", "new-uuid", "conflict-uuid")
            docs = {
                "new-uuid": _domain(good, image_path),
                "conflict-uuid": _domain(protected, Path("/other-allocation")),
            }
            with (
                patch.object(runtime, "inspect", return_value=baseline),
                patch.object(runtime, "account_guard"),
                patch.object(runtime, "_create_workspace",
                             side_effect=lambda *_: image_path.mkdir(parents=True)),
                patch.object(runtime.qemu, "start", side_effect=RuntimeError("create failed"))
                as start,
                patch.object(runtime.qemu, "_domain_xml",
                             side_effect=lambda _config, _owner, uuid: docs[uuid]),
                patch.object(runtime.qemu, "_domain_uuids", side_effect=[
                    identities, identities, identities, identities,
                    ("protected-uuid", "conflict-uuid"),
                ]),
                patch.object(runtime.qemu, "scrub_unattached_seeds") as scrub,
                patch.object(runtime.qemu, "_system_virsh") as virsh,
            ):
                with self.assertLogs(level="ERROR") as messages:
                    with self.assertRaisesRegex(RuntimeError, "create failed"):
                        runtime.run(launch, bridge="br0", gateway="192.168.0.1",
                                    reserved_ips=launch.addresses, libvirt_uid=999)
            self.assertEqual(start.call_args.kwargs, {
                "guests": launch.guests,
                "bridge_gateway": ("br0", "192.168.0.1"),
                "fresh_workspace": True,
            })
            virsh.assert_called_once_with(launch.config, launch.owner, "destroy", "new-uuid")
            scrub.assert_called_once_with(launch.config, launch.owner)
            self.assertIn("conflict-uuid", " ".join(messages.output))
            self.assertTrue(image_path.is_dir())


def _domain(name, image_path):
    return ElementTree.fromstring(
        f"<domain><name>{name}</name><devices>"
        f"<disk type='file'><target dev='vda'/><source file='{image_path}/{name}.qcow2'/></disk>"
        f"<disk type='file'><target dev='vdb'/><source file='{image_path}/user_data_{name}.img'/>"
        "</disk></devices></domain>"
    )


def _fixture_seed_files(launch, names):
    config, owner = launch.config, launch.owner
    trust = Path(config["ssh_known_hosts_file"])
    trust.parent.mkdir(parents=True)
    temporary = Path(config["tmp_dir"])
    temporary.mkdir()
    files = {}
    for name in names:
        copies = tuple(path / f"user_data_{name}.yml" for path in (temporary, temporary.parent))
        for path in copies:
            path.touch()
        files[name] = copies
    addresses = (*owner.base_ips, *(guest.ip for guest in launch.guests))
    trust.write_text("".join(f"{ip} ssh-ed25519 fixture\n" for ip in addresses), encoding="ascii")
    return files, trust


def _with_kubernetes(experiment, vm_ids=(1, 2)):
    return replace(
        experiment,
        run=replace(experiment.run, targets=("infrastructure", "software")),
        software=(ModuleSelection(
            "k8s", KUBERNETES, Selector("cloud", ()), vm_ids,
            freeze({"kube_version": "v1.27.0"}), freeze({}),
        ),),
    )


def _phase_launch():
    return runtime.plan(
        _with_kubernetes(_experiment(Path("/allocation"))),
        (HostCapacity("local", (3, 11)),), repo_root=Path("/source"), username="operator",
        base_recipes={
            "k8s": _recipe(("playbooks/resource_manager/k8s_base_install.yml",), {}),
        },
    )


def _bound_fixture(launch):
    return tuple(
        runtime.qemu.BoundDomain(
            "local", f"verified-{index}", guest.name,
            (f"/allocation/.continuum/images/{guest.name}.qcow2",
             f"/allocation/.continuum/images/user_data_{guest.name}.img"),
        )
        for index, guest in enumerate(launch.guests, start=1)
    )


def _deployment_options(launch):
    return {
        "bridge": "br0", "gateway": "192.168.0.1", "reserved_ips": launch.addresses,
        "libvirt_uid": 999,
    }


class RetainedAdmissionTests(unittest.TestCase):
    """Use typed receipts with mocked host admission, libvirt and guest SSH."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.base = root / "retained"
        self.base.mkdir(mode=0o700)
        self.repo = Path(__file__).resolve().parents[2]
        self.source = root / "experiment.yaml"
        case = self.repo / (
            "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"
        )
        self.document = yaml.safe_load(case.read_bytes())
        self.document.pop("benchmark")
        self.document["use"]["environment"] = "environment.yaml"
        self.document["infrastructure"]["network"] = {"emulation": False}
        self.environment_path = root / "environment.yaml"
        self.environment = {
            "schema_version": 1, "kind": "ContinuumEnvironment",
            "provider": {"name": "qemu", "config": {
                "base_path": str(self.base), "delete_on_exit": False,
            }},
        }
        self.capacities = (HostCapacity("local", (3, 11)),)
        username = pwd.getpwuid(os.geteuid()).pw_name
        full = self.resolve(["infrastructure", "software"])
        launch = runtime.plan(
            full, self.capacities, repo_root=self.repo, username=username,
            base_recipes={
                "k8s-main": _recipe(
                    ("playbooks/resource_manager/k8s_base_install.yml",), {},
                ),
                "endpoint-runtime": _recipe(
                    ("playbooks/resource_manager/endpoint_base_install.yml",), {},
                ),
            },
        )
        qemu = runtime.qemu
        self.domains = tuple(qemu._bound_domain(
            launch.config, launch.owner, str(UUID(int=index)), guest.name,
        ) for index, guest in enumerate(launch.guests, start=1))
        self.deployment = runtime._deployment(launch, self.domains)
        self.reserved = {guest.ip for guest in launch.guests}
        self.lock_path = self.base / ".continuum/experiment_lock.json"
        prior = self.resolve(["infrastructure"], prepare=True)
        prepared = write_lock(self.lock_path, prior)
        self.state = record_infrastructure(
            prior, prepared, self.deployment.owners, self.deployment.allocations,
            str(UUID(int=100)), self.deployment.bindings, datetime.now(timezone.utc),
        )
        write_state(prior, prepared, self.deployment.owners, self.deployment.allocations,
                    self.state)
        self.experiment = self.resolve(["software"])
        key, trust = self.deployment.ssh_key, self.deployment.known_hosts
        key.parent.mkdir(mode=0o755)
        key.write_text("private fixture\n", encoding="ascii")
        self.pins = "".join(
            f"{binding.ip} ssh-ed25519 "
            + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes([index]) * 32)
            .decode("ascii") + "\n"
            for index, binding in enumerate(self.deployment.bindings, start=1)
        )
        trust.write_text(self.pins, encoding="ascii")
        key.chmod(0o600)
        trust.chmod(0o600)
        self.events = []
        self.running = self.transient = tuple(domain.uuid for domain in self.domains)
        self.disk_drift = False
        self.ssh_error = None
        # Host ancestry is environment-owned, including sandbox UID remapping.
        self.enterContext(patch.object(runtime, "_inspect_workspace_root"))
        self.enterContext(patch.object(qemu, "_system_virsh", self.system_virsh))
        self.enterContext(patch.object(qemu, "verify_pinned_guest", self.check_ssh))
        self.enterContext(patch.object(runtime, "account_guard", self.guard))
        self.destroy = self.enterContext(patch.object(qemu, "destroy_bound_domains"))

    def resolve(self, targets, prepare=False):
        self.document["run"].update(targets=targets, prepare_for_resume=prepare)
        self.source.write_text(yaml.safe_dump(self.document), encoding="utf-8")
        self.environment_path.write_text(yaml.safe_dump(self.environment), encoding="utf-8")
        return resolve_experiment(self.source)

    @contextmanager
    def guard(self):
        self.events.append("lock")
        try:
            yield
        finally:
            self.events.append("unlock")

    def system_virsh(self, _config, _owner, *args):
        self.events.append("virsh")
        if args[0] == "list":
            self.assertIn("--state-running", args)
            self.assertIn("--transient", args)
            return sorted(set(self.running).intersection(self.transient))
        domain = next(item for item in self.domains if item.uuid == args[-1])
        overlay, seed = domain.disks
        if self.disk_drift and "ssh" in self.events:
            overlay += ".foreign"
        return [
            f"<domain><uuid>{domain.uuid}</uuid><name>{domain.name}</name><devices>"
            f"<disk type='file' device='disk'><source file='{overlay}'/><target dev='vda'/></disk>"
            f"<disk type='file' device='disk'><source file='{seed}'/><target dev='vdb'/></disk>"
            "</devices></domain>",
        ]

    def check_ssh(self, config, _owner, name, ip, **_kwargs):
        self.events.append("ssh")
        self.assertTrue(config["ssh_pinned_host_keys"])
        self.assertIn((name, ip), {(row.name, row.ip) for row in self.deployment.bindings})
        if self.ssh_error:
            raise self.ssh_error

    def admit(self):
        return runtime.admit_retained(
            self.experiment, self.capacities, repo_root=self.repo, reserved_ips=self.reserved,
        )

    def test_replays_receipts_and_checks_exact_domains_under_guard(self):
        with self.admit() as (state, deployment):
            self.assertEqual(state, self.state)
            self.assertEqual(deployment, self.deployment)
            self.assertEqual(self.events[0], "lock")
            self.assertEqual(self.events[-1], "virsh")
            self.assertIn("ssh", self.events)
        self.assertEqual(self.events[-1], "unlock")
        self.destroy.assert_not_called()

    def test_verified_exit_callback_runs_after_final_ssh_only_on_normal_body(self):
        completed = Mock(side_effect=lambda: self.events.append("complete"))
        with patch.object(runtime, "_inspect_workspace_root"):
            with runtime.admit_retained(
                self.experiment, self.capacities, repo_root=self.repo,
                reserved_ips=self.reserved, on_verified_exit=completed,
            ):
                self.events.append("body")
        self.assertLess(self.events.index("body"), self.events.index("complete"))
        self.assertEqual(self.events[-2:], ["complete", "unlock"])
        self.assertIn("ssh", self.events[self.events.index("body"):])
        completed.reset_mock()
        with patch.object(runtime, "_inspect_workspace_root"):
            with self.assertRaisesRegex(RuntimeError, "phase failed"):
                with runtime.admit_retained(
                    self.experiment, self.capacities, repo_root=self.repo,
                    reserved_ips=self.reserved, on_verified_exit=completed,
                ):
                    raise RuntimeError("phase failed")
        completed.assert_not_called()

    def test_post_body_disk_drift_cannot_complete_attempt(self):
        completed = Mock()
        with patch.object(runtime, "_inspect_workspace_root"):
            with self.assertRaises(RuntimeError):
                with runtime.admit_retained(
                    self.experiment, self.capacities, repo_root=self.repo,
                    reserved_ips=self.reserved, on_verified_exit=completed,
                ):
                    self.disk_drift = True
        completed.assert_not_called()

    def test_explicit_retained_producer_accepts_exact_stock_base_recipes(self):
        producer = self.resolve(["infrastructure"], prepare=True)
        recipes = {
            "k8s-main": _recipe(
                ("playbooks/resource_manager/k8s_base_install.yml",), {},
            ),
            "endpoint-runtime": _recipe(
                ("playbooks/resource_manager/endpoint_base_install.yml",), {},
            ),
        }
        with patch.object(runtime, "admit_hosts", return_value=self.capacities):
            launch = runtime.prepare(producer, repo_root=self.repo, base_recipes=recipes)
        self.assertEqual(len(launch.guests), len(producer.infrastructure.resources))
        self.assertFalse(launch.config["infrastructure"]["delete"])

    def test_prior_lock_must_describe_the_completed_preparation_leg(self):
        for targets in (["infrastructure"], ["infrastructure", "software"]):
            with self.subTest(targets=targets):
                prior = self.resolve(targets)
                self.assertEqual(prepare_lock(prior).resume_fingerprint,
                                 self.state.resume_fingerprint)
                write_lock(self.lock_path, prior)
                with self.assertRaisesRegex(ValueError, "prior lock"):
                    with self.admit():
                        self.fail("wrong prior leg admitted")
        self.assertNotIn("virsh", self.events)

    def test_prior_teardown_intent_rejects_leftover_guests(self):
        self.environment["provider"]["config"]["delete_on_exit"] = True
        prior = self.resolve(["infrastructure"], prepare=True)
        self.assertEqual(prepare_lock(prior).resume_fingerprint, self.state.resume_fingerprint)
        write_lock(self.lock_path, prior)
        with self.assertRaisesRegex(ValueError, "prior lock"):
            with self.admit():
                self.fail("teardown-requested guests admitted")
        self.assertNotIn("virsh", self.events)

    def test_incompatible_prior_lock_fails_even_with_matching_typed_state(self):
        self.document["infrastructure"]["clusters"][0]["resources"]["vms"]["spec"]["cores"] = 4
        write_lock(self.lock_path, self.resolve(["infrastructure"], prepare=True))
        with self.assertRaisesRegex(ValueError, "prior lock is incompatible"):
            with self.admit():
                self.fail("incompatible prior lock admitted")
        self.assertNotIn("virsh", self.events)

    def test_extra_base_address_is_not_part_of_retained_workload_reservation(self):
        self.reserved.add("192.0.2.5")
        with self.assertRaisesRegex(ValueError, "exact workload addresses"):
            with self.admit():
                self.fail("inexact address reservation admitted")
        self.assertEqual(self.events, [])

    def test_guest_ssh_failure_preserves_receipts_and_domains(self):
        self.ssh_error = RuntimeError("Cannot verify pinned QEMU guest identity")
        lock_before = self.lock_path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "Cannot verify pinned QEMU guest identity"):
            with self.admit():
                self.fail("SSH identity failure admitted")
        self.assertEqual(self.events[-1], "unlock")
        self.assertEqual(self.lock_path.read_bytes(), lock_before)
        self.destroy.assert_not_called()

    def test_unchanged_name_cannot_substitute_for_missing_or_persistent_uuid(self):
        for attr in ("running", "transient"):
            with self.subTest(inventory=attr), patch.object(
                self, attr, (str(UUID(int=99)), *getattr(self, attr)[1:]),
            ):
                with self.assertRaisesRegex(RuntimeError, "running transient"):
                    with self.admit():
                        self.fail("replacement or persistent domain admitted")
        self.assertNotIn("ssh", self.events)
        self.destroy.assert_not_called()

    def test_disk_drift_after_pinned_ssh_never_yields_or_tears_down(self):
        self.disk_drift = True
        with self.assertRaisesRegex(RuntimeError, "Protected QEMU domain"):
            with self.admit():
                self.fail("changed disk identity admitted")
        self.assertIn("ssh", self.events)
        self.destroy.assert_not_called()

    def test_pin_file_must_cover_exact_ips_once_with_distinct_keys(self):
        trust = self.deployment.known_hosts
        first, second, *others = self.pins.splitlines()
        duplicated_key = second.split()[0] + " " + " ".join(first.split()[1:])
        for lines in ([first, first, *others], [first, duplicated_key, *others],
                      [first, *others], [first, second, *others, "unexpected row"]):
            with self.subTest(lines=len(lines)):
                trust.write_text("\n".join(lines) + "\n", encoding="ascii")
                with self.assertRaisesRegex(RuntimeError, "known_hosts"):
                    with self.admit():
                        self.fail("invalid SSH trust admitted")
        self.assertNotIn("ssh", self.events)

    def test_key_must_be_private_regular_owner_file_with_one_link(self):
        key = self.deployment.ssh_key
        key.chmod(0o640)
        with self.assertRaisesRegex(RuntimeError, "private retained QEMU file"):
            with self.admit():
                self.fail("group-readable key admitted")
        key.chmod(0o600)
        key.with_name("linked").hardlink_to(key)
        with self.assertRaisesRegex(RuntimeError, "private retained QEMU file"):
            with self.admit():
                self.fail("hard-linked key admitted")
        self.assertNotIn("ssh", self.events)
