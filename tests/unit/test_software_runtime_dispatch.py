"""Offline module-owned software admission, inventory and ordering contracts."""

from copy import deepcopy
from dataclasses import replace
import base64
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from jinja2 import Environment, StrictUndefined
import yaml

from input.configuration.descriptor_discovery import ModuleKind, discover_modules
from modules.runtime_dispatch import (
    PreparedSoftware,
    SoftwareRuntime,
    RetainedSoftwareEvidence,
    load_software_runtimes,
)
from input.configuration.resolved_lock import prepare_lock
from input.configuration.resolved_experiment import freeze
from input.configuration.runtime_receipt import write_private_receipt
from tests.unit import test_scoped_software as scoped_fixture
from tests.unit import test_ordinary_workload as ordinary_fixture
from tests.unit import test_qemu_runtime as qemu_fixture
from resource_manager.owned_plan import build_plan


ROOT = Path(__file__).resolve().parents[2]


class SoftwareRuntimeDispatchTests(unittest.TestCase):
    """Use module fixtures through the existing software execution entry point."""

    def setUp(self):
        self.fixture = scoped_fixture.ScopedSoftwareTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.experiment, self.plan = self.fixture.experiment, self.fixture.plan

    def test_retained_verification_is_optional_for_old_callers_and_required_for_resume(self):
        from modules.software import phase_execution
        runtime = SoftwareRuntime("fixture", mock.Mock(), mock.Mock(), mock.Mock())
        self.assertIsNone(runtime.verify_retained)
        with self.assertRaisesRegex(ValueError, "retained"):
            replace(runtime, verify_retained=True)
        owner = next(iter(load_software_runtimes(self.experiment, self.plan, repo_root=ROOT)))
        with mock.patch.object(phase_execution, "load_software_runtimes", return_value={owner: runtime}), \
             self.assertRaisesRegex(ValueError, owner.id):
            phase_execution.retained_runtimes(self.experiment, self.plan, repo_root=ROOT)
        runtime.prepare.assert_not_called()

    def test_cold_software_imports_have_no_process_side_effects(self):
        import subprocess
        import sys
        code = ("import subprocess; from unittest.mock import patch; "
                "p=patch.object(subprocess,'Popen',side_effect=AssertionError('unexpected effect')); "
                "p.start(); import modules.software.endpoint_runtime.runtime; "
                "import modules.software.kubernetes.runtime; import modules.software.phase_execution")
        result = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                                capture_output=True, timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def bindings(self):
        """Load every selected software owner with pure preflight."""
        return load_software_runtimes(self.experiment, self.plan, repo_root=ROOT)

    def test_stock_package_version_is_admitted_by_its_module_preflight(self):
        selected = self.experiment.software[0]
        self.assertEqual(selected.descriptor.name, "kubernetes")
        invalid = replace(selected, config=freeze({**selected.config, "kube_version": "v1.29.0"}))
        experiment = replace(self.experiment, software=(invalid, *self.experiment.software[1:]))
        with self.assertRaisesRegex(ValueError, "qualified v1.27.0"):
            load_software_runtimes(experiment, self.plan, repo_root=ROOT)

    def test_module_evidence_is_private_isolated_and_survives_scratch_cleanup(self):
        runtimes = dict(self.bindings())
        contexts = []
        for owner, runtime in tuple(runtimes.items()):
            def prepare(context, original=runtime.prepare):
                contexts.append(context)
                write_private_receipt(context.evidence_root / "proof.json", b"{}\n", "proof")
                return original(context)
            runtimes[owner] = replace(runtime, prepare=prepare)
        with mock.patch("modules.software.phase_execution.load_software_runtimes",
                        return_value=runtimes):
            self.fixture.execute()
        self.assertEqual(len({context.evidence_root for context in contexts}), 2)
        for context in contexts:
            expected = tuple(guest for vm_id in context.selection.assigned_vm_ids
                             for guest in self.fixture.guests if guest.vm_id == vm_id)
            self.assertEqual(context.assigned_guests, expected)
            self.assertFalse(context.scratch.exists())
            self.assertEqual(context.evidence_root.stat().st_mode & 0o777, 0o700)
            self.assertEqual(context.evidence_root.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual((context.evidence_root / "proof.json").read_bytes(), b"{}\n")

    def test_retained_context_preserves_only_its_full_selected_guest_bindings(self):
        """No fresh forwards or broader deployment set is needed for assigned read proof."""
        from modules.software import phase_execution
        contexts = []

        def verify(context, _prior):
            contexts.append(context)

        runtimes = {owner: replace(runtime, verify_retained=verify)
                    for owner, runtime in self.bindings().items()}
        destination = self.fixture.root / "retained"
        destination.mkdir(mode=0o700)
        prior = RetainedSoftwareEvidence(
            None, SimpleNamespace(guests=self.fixture.guests), self.fixture.root,
            "a" * 64, None, self.fixture.authority,
        )
        phase_execution.verify_retained_software(
            self.experiment, self.plan, self.fixture.guests, self.fixture.runner,
            ssh_key=self.fixture.key, known_hosts=self.fixture.known_hosts,
            invocation_dir=destination, prior_evidence=prior, runtimes=runtimes,
        )
        self.assertEqual(len(contexts), 2)
        for context in contexts:
            expected = tuple(guest for vm_id in context.selection.assigned_vm_ids
                             for guest in self.fixture.guests if guest.vm_id == vm_id)
            self.assertEqual(context.assigned_guests, expected)
            self.assertIsNone(context.forwards)
        self.fixture.runner.run_command.assert_not_called()
        self.fixture.runner.run_scoped_playbook.assert_not_called()

    def test_existing_evidence_root_rejects_before_module_preparation(self):
        for symlink in (False, True):
            with self.subTest(symlink=symlink), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                if symlink:
                    (root / "software").symlink_to(self.fixture.root, target_is_directory=True)
                else:
                    (root / "software").mkdir()
                with (
                    mock.patch("modules.software.phase_execution.load_software_runtimes",
                               return_value={owner: replace(runtime, prepare=mock.Mock())
                                             for owner, runtime in self.bindings().items()}) as load,
                    self.assertRaises(FileExistsError),
                ):
                    self.fixture.execute(invocation_dir=root)
                for runtime in load.return_value.values():
                    runtime.prepare.assert_not_called()
        self.fixture.runner.run_scoped_playbook.assert_not_called()

    def test_failure_evidence_survives_and_cleanup_preserves_primary_exception(self):
        for failing_stage in ("prepare", "after_action"):
            with self.subTest(stage=failing_stage), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                temporary = tempfile.TemporaryDirectory(dir=root)
                cleanup = temporary.cleanup
                self.addCleanup(cleanup)
                temporary.cleanup = mock.Mock(side_effect=OSError("scratch cleanup failed"))
                primary = RuntimeError("module failed")
                contexts = []
                runtimes = dict(self.bindings())
                owner = next(iter(runtimes))
                original = runtimes[owner].prepare

                def fail():
                    raise primary

                def prepare(context):
                    contexts.append(context)
                    write_private_receipt(context.evidence_root / "failure.json", b"{}\n", "proof")
                    if failing_stage == "prepare":
                        fail()
                    result = original(context)
                    return replace(result, after_action=lambda _ordinal: fail())

                runtimes[owner] = replace(runtimes[owner], prepare=prepare)
                with (
                    mock.patch("modules.software.phase_execution.load_software_runtimes",
                               return_value=runtimes),
                    mock.patch("modules.software.phase_execution.tempfile.TemporaryDirectory",
                               return_value=temporary),
                    self.assertRaises(RuntimeError) as raised,
                ):
                    self.fixture.execute(invocation_dir=root)
                self.assertIs(raised.exception, primary)
                self.assertTrue(any("scratch cleanup failed" in note
                                    for note in getattr(primary, "__notes__", ())))
                self.assertEqual((contexts[0].evidence_root / "failure.json").read_bytes(), b"{}\n")

    def test_pure_preflight_and_base_recipes_preserve_existing_qualified_inputs(self):
        """Both owners expose current exact QEMU recipe inputs without guest calls."""
        runtimes = self.bindings()
        recipes = {owner.id: runtime.base_recipe(
            next(module for module in self.experiment.software if module.id == owner.id),
            self.fixture.authority,
        ) for owner, runtime in runtimes.items()}
        self.assertEqual(recipes["k8s-main"].playbooks,
                         ("playbooks/resource_manager/k8s_base_install.yml",
                          "playbooks/infrastructure/common_base_install.yml"))
        self.assertEqual(dict(recipes["k8s-main"].variables), {
            "registry_ip": self.fixture.authority, "continuum_k8s_package_version": "1.27.0-2.1",
            "continuum_containerd_package_version": "1.7.27-1",
            "continuum_install_binary_override": False,
            "continuum_kubeversion": "1.27.0", "continuum_kubeversion_major": "v1.27",
            "continuum_kubeversionstrp": "v1270",
            "kubeversion": "1.27.0", "kubeversion_major": "v1.27", "kubeversionstrp": "v1270",
        })
        self.assertEqual(recipes["endpoint-runtime"].playbooks,
                         ("playbooks/resource_manager/endpoint_base_install.yml",
                          "playbooks/infrastructure/common_base_install.yml"))
        self.assertEqual(dict(recipes["endpoint-runtime"].variables), {})
        self.fixture.runner.run_command.assert_not_called()
        self.fixture.runner.run_scoped_playbook.assert_not_called()

    def test_optional_cri_fingerprint_does_not_change_stock_recipe_or_pin(self):
        """The base identity binds only the manifest digest, never artifact or activation inputs."""
        from modules.software.kubernetes import runtime as provider
        selection = next(module for module in self.experiment.software
                         if module.descriptor.name == "kubernetes")
        stock = provider.base_recipe(selection, self.fixture.authority)
        option = {"schema_version": 1, "manifest": "/private/profile.json", "sha256": "a" * 64}
        profiled = provider.base_recipe(replace(selection, config={
            **selection.config, "cri_profile": option}), self.fixture.authority)
        self.assertEqual(profiled.playbooks, stock.playbooks)
        self.assertEqual(dict(profiled.variables), {
            **stock.variables, "continuum_cri_profile_fingerprint": "a" * 64})
        self.assertEqual(profiled.variables["continuum_containerd_package_version"], "1.7.27-1")
        self.assertNotIn("/private/profile.json", profiled.variables.values())

    def test_containerd_package_template_renders_stock_pin_and_unset_legacy(self):
        runtimes = self.bindings()
        owner = next(owner for owner in runtimes if owner.id == "k8s-main")
        selection = next(module for module in self.experiment.software if module.id == owner.id)
        recipe = runtimes[owner].base_recipe(selection, self.fixture.authority)
        tasks = yaml.safe_load((ROOT / "roles/resource_manager/containerd_setup/tasks/main.yml")
                               .read_text(encoding="utf-8"))
        task = next(task for task in tasks if task["name"] == "Install containerd package")
        template = Environment(undefined=StrictUndefined).from_string(
            task["ansible.builtin.apt"]["name"]
        )
        for variables, expected in ((dict(recipe.variables), "containerd.io=1.7.27-1"),
                                    ({}, "containerd.io")):
            with self.subTest(variables=variables):
                self.assertEqual(template.render(variables), expected)

    def test_stock_containerd_pin_changes_the_admitted_base_cache_identity(self):
        runtimes = self.bindings()
        owner = next(owner for owner in runtimes if owner.id == "k8s-main")
        selection = next(module for module in self.experiment.software if module.id == owner.id)
        stock = runtimes[owner].base_recipe(selection, self.fixture.authority)
        qemu_runtime = qemu_fixture.runtime
        recipe = qemu_runtime.qemu.BaseRecipe(stock.playbooks, {
            **qemu_fixture.cache_identity(), **stock.variables,
        })
        experiment = qemu_fixture._with_kubernetes(qemu_fixture._experiment(Path("/allocation")))
        launch = qemu_runtime.plan(
            experiment, (qemu_fixture.HostCapacity("local", tuple(range(8))),),
            repo_root=ROOT, username="operator", base_recipes={"k8s": recipe},
        )
        name = launch.owner.base_names[0]
        before = qemu_runtime.qemu._expected_base_image_metadata(
            launch.config, (launch.owner,), name, timezone="Etc/UTC",
        )
        self.assertEqual(before["base_recipe_inputs"]["canonical_variables"][
            "continuum_containerd_package_version"], "1.7.27-1")
        self.assertIn("roles/resource_manager/containerd_setup/tasks/main.yml",
                      {item["path"] for item in before["base_install_fingerprints"]})
        changed = dict(launch.config)
        changed["qemu_base_recipes"] = {
            **launch.config["qemu_base_recipes"],
            name: qemu_runtime.qemu.BaseRecipe(recipe.playbooks, {
                **recipe.variables, "continuum_containerd_package_version": "different-test-pin",
            }),
        }
        after = qemu_runtime.qemu._expected_base_image_metadata(
            changed, (launch.owner,), name, timezone="Etc/UTC",
        )
        stored = {"protocol": 1, "status": "ok", "metadata_b64":
                  base64.b64encode(json.dumps(before).encode()).decode()}
        with mock.patch.object(qemu_runtime.qemu, "_host_cache_operation", return_value=stored):
            self.assertIsNone(qemu_runtime.qemu._base_image_cache_invalid_reason(
                launch.config, (launch.owner,), name, machine=mock.Mock(), expected=before,
            ))
            self.assertEqual(qemu_runtime.qemu._base_image_cache_invalid_reason(
                changed, (launch.owner,), name, machine=mock.Mock(), expected=after,
            ), "metadata base_recipe_inputs mismatch")

    def test_retained_infrastructure_intent_loads_without_software_execution_authority(self):
        experiment = replace(self.experiment, benchmark=None, run=replace(
            self.experiment.run, targets=("infrastructure",), prepare_for_resume=True,
            required_prior_phase=None,
        ))
        prepared = prepare_lock(experiment)
        runtimes = load_software_runtimes(experiment, prepared.plan, repo_root=ROOT)
        self.assertEqual({owner.id for owner in runtimes}, {
            module.id for module in experiment.software
        })
        self.fixture.experiment = experiment
        with (
            mock.patch("modules.software.phase_execution.load_software_runtimes") as load,
            self.assertRaisesRegex(ValueError, "software phase"),
        ):
            self.fixture.execute(plan=prepared.plan)
        load.assert_not_called()
        self.fixture.runner.run_command.assert_not_called()
        self.fixture.runner.run_scoped_playbook.assert_not_called()

    def execute_with(self, transform):
        """Replace only the endpoint prepared result to exercise core admission."""
        runtimes = dict(self.bindings())
        endpoint = next(owner for owner in runtimes if owner.id == "endpoint-runtime")
        original = runtimes[endpoint]

        def prepare(context):
            result = original.prepare(context)
            self.assertIsInstance(result, PreparedSoftware)
            return transform(result)

        runtimes[endpoint] = replace(original, prepare=prepare)
        with mock.patch("modules.software.phase_execution.load_software_runtimes",
                        return_value=runtimes):
            self.fixture.execute()

    def test_all_prepared_inventories_are_validated_before_first_playbook(self):
        """Unsafe later inventories cannot follow an already mutated Kubernetes action."""
        def bad_host(prepared):
            inventory = deepcopy(prepared.inventories[0])
            inventory["all"]["children"]["endpoints"]["hosts"]["vm_3"]["ansible_host"] = "other"
            return replace(prepared, inventories=(inventory,))

        with self.assertRaises(ValueError):
            self.execute_with(bad_host)
        self.fixture.runner.run_scoped_playbook.assert_not_called()

    def test_endpoint_role_users_resolve_to_each_admitted_ssh_login(self):
        """Both endpoint roles configure each guest's actual login rather than ubuntu."""
        self.fixture.execute()
        inventory = self.fixture.inventories[-1][1]["all"]
        hosts = inventory["children"]["endpoints"]["hosts"]
        renderer = Environment(undefined=StrictUndefined)
        for alias, username in (("vm_3", "endpoint3_runner"), ("vm_4", "endpoint4_runner")):
            self.assertEqual(hosts[alias]["ansible_user"], username)
            for role_variable in ("rm_docker_setup_username", "rm_endpoint_runtime_username"):
                with self.subTest(alias=alias, role_variable=role_variable):
                    resolved = renderer.from_string(inventory["vars"][role_variable]).render(
                        **hosts[alias],
                    )
                    self.assertEqual(resolved, username)

    def test_fully_readonly_prepared_inventories_dispatch_successfully(self):
        """Every owner may supply recursively frozen inventory mappings."""
        runtimes = dict(self.bindings())
        for owner, runtime in tuple(runtimes.items()):
            def prepare(context, original=runtime.prepare):
                prepared = original(context)
                return replace(prepared, inventories=tuple(
                    freeze(inventory) for inventory in prepared.inventories
                ))

            runtimes[owner] = replace(runtime, prepare=prepare)
        with mock.patch("modules.software.phase_execution.load_software_runtimes",
                        return_value=runtimes):
            self.fixture.execute()
        self.assertEqual(len(self.fixture.inventories), 3)

    def test_nested_readonly_transport_variables_reject_before_any_playbook(self):
        """Read-only nested mappings retain the existing reserved-variable admission rule."""
        def unsafe(prepared):
            inventory = deepcopy(prepared.inventories[0])
            inventory["all"]["vars"] = {
                "nested": [{"ansible_ssh_common_args": "-o StrictHostKeyChecking=no"}],
            }
            return replace(prepared, inventories=(freeze(inventory),))

        with self.assertRaisesRegex(ValueError, "reserved transport"):
            self.execute_with(unsafe)
        self.fixture.runner.run_scoped_playbook.assert_not_called()

    def test_readonly_module_interpreter_override_rejects_before_inventory_snapshot(self):
        def unsafe(prepared):
            inventory = deepcopy(prepared.inventories[0])
            inventory["all"]["vars"] = {
                "nested": [{"ansible_python_interpreter": "/usr/bin/python3"}],
            }
            return replace(prepared, inventories=(freeze(inventory),))

        with (
            mock.patch("modules.software.phase_execution._inventory_bytes") as snapshot,
            self.assertRaisesRegex(ValueError, "reserved transport"),
        ):
            self.execute_with(unsafe)
        snapshot.assert_not_called()
        self.fixture.runner.run_scoped_playbook.assert_not_called()

    def test_nested_vars_and_duplicate_aliases_reject_before_first_playbook(self):
        """Transport variables are forbidden at all nesting levels and hosts are unique."""
        for mode in ("all", "nested", "host", "duplicate", "nested_group", "cardinality"):
            with self.subTest(mode=mode):
                def changed(prepared, mode=mode):
                    inventory = deepcopy(prepared.inventories[0])
                    endpoints = inventory["all"]["children"]["endpoints"]
                    if mode == "all":
                        inventory["all"]["vars"] = {"ansible_connection": "local"}
                    elif mode == "nested":
                        endpoints["vars"] = {"data": [{"ansible_ssh_common_args": "-oBad"}]}
                    elif mode == "host":
                        endpoints["hosts"]["vm_3"]["ansible_connection"] = "local"
                    elif mode == "duplicate":
                        inventory["all"]["children"]["other"] = deepcopy(endpoints)
                    elif mode == "nested_group":
                        inventory["all"]["children"] = {"outer": {"children": {
                            "endpoints": endpoints,
                        }, "vars": {"ansible_user": "foreign"}}}
                    else:
                        return replace(prepared, inventories=())
                    return replace(prepared, inventories=(inventory,))

                with self.assertRaises(ValueError):
                    self.execute_with(changed)
                self.fixture.runner.run_scoped_playbook.assert_not_called()

    def test_every_readonly_prepare_finishes_before_first_playbook(self):
        """A later module's failed read-only admission prevents every playbook effect."""
        def rejected(_prepared):
            raise ValueError("later prepare failed")

        with self.assertRaisesRegex(ValueError, "later prepare"):
            self.execute_with(rejected)
        self.fixture.runner.run_scoped_playbook.assert_not_called()

    def test_original_global_order_and_each_module_subsequence_are_preserved(self):
        """Interleaving owners does not authorize regrouping their actions."""
        infrastructure, software, benchmark = self.plan.phases
        registry, cluster, endpoint = software.actions
        changed = replace(software, actions=(registry, endpoint, cluster))
        self.fixture.execute(plan=replace(
            self.plan, phases=(infrastructure, changed, benchmark),
        ))
        self.assertEqual([call[0] for call in self.fixture.inventories],
                         [registry.action.playbook, endpoint.action.playbook,
                          cluster.action.playbook])

    def test_inventory_is_snapshotted_before_callbacks_can_change_later_objects(self):
        """Postchecks cannot replace an already admitted later inventory."""
        runtimes = dict(self.bindings())
        endpoint = next(owner for owner in runtimes if owner.id == "endpoint-runtime")
        original = runtimes[endpoint]
        observed = []

        def prepare(context):
            prepared = original.prepare(context)
            observed.append(prepared.inventories[0])
            return prepared

        runtimes[endpoint] = replace(original, prepare=prepare)
        kube = next(owner for owner in runtimes if owner.id == "k8s-main")
        kube_original = runtimes[kube]

        def kube_prepare(context):
            prepared = kube_original.prepare(context)

            def after(index):
                prepared.after_action(index)
                observed[0]["all"]["children"]["endpoints"]["hosts"]["vm_3"]["ansible_host"] = "bad"

            return replace(prepared, after_action=after)

        runtimes[kube] = replace(kube_original, prepare=kube_prepare)
        with mock.patch("modules.software.phase_execution.load_software_runtimes",
                        return_value=runtimes):
            self.fixture.execute()
        endpoint_inventory = self.fixture.inventories[-1][1]
        self.assertEqual(endpoint_inventory["all"]["children"]["endpoints"]["hosts"]["vm_3"]
                         ["ansible_host"], self.fixture.guests[2].ip)

    def test_installed_software_extension_needs_no_core_name_switch(self):
        """A third module supplies its exact origin-bound typed handlers independently."""
        fixture = ordinary_fixture.OrdinaryWorkloadTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        experiment = fixture.resolve()
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        package = root / "modules/software/third"
        package.mkdir(parents=True)
        (package / "descriptor.py").write_text(
            "from dataclasses import replace\n"
            "from modules.software.endpoint_runtime.descriptor import DESCRIPTOR as BASE\n"
            "DESCRIPTOR = replace(BASE, name='third')\n", encoding="utf-8",
        )
        (package / "runtime.py").write_text(
            "from modules.runtime_dispatch import SoftwareRuntime\n"
            "SEEN = []\n"
            "def preflight(experiment, plan, selection, actions):\n"
            "    SEEN.append((experiment, plan, selection, actions))\n"
            "RUNTIME = SoftwareRuntime('third', preflight, lambda s, a: None, lambda c: None)\n",
            encoding="utf-8",
        )
        descriptor = discover_modules(root / "modules")[(ModuleKind.SOFTWARE, "third")]
        selected = replace(experiment.software[0], descriptor=descriptor)
        experiment = replace(experiment, software=(selected,))
        plan = build_plan(experiment)
        runtime, = load_software_runtimes(experiment, plan, repo_root=root).values()
        self.assertIsInstance(runtime, SoftwareRuntime)
        self.assertEqual(runtime.module_type, "third")
        recorded, = runtime.preflight.__globals__["SEEN"]
        self.assertIs(recorded[0], experiment)
        self.assertIs(recorded[1], plan)
        self.assertIs(recorded[2], selected)
