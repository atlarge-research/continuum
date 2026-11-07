"""Offline coverage of the local canonical QEMU runtime boundary."""

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from xml.etree import ElementTree

from input.configuration.resolved_experiment import (
    Infrastructure, ModuleSelection, Network, ProviderSelection, ResolvedExperiment,
    Resource, Run, Selector, VmSpec, freeze,
)
from modules.benchmarks.image_classification.descriptor import DESCRIPTOR as BENCHMARK
from modules.infrastructure.qemu.descriptor import DESCRIPTOR
from modules.infrastructure.qemu.placement import HostCapacity
from modules.infrastructure.qemu import runtime
from modules.software.endpoint_runtime.descriptor import DESCRIPTOR as ENDPOINT
from modules.software.kubernetes.descriptor import DESCRIPTOR as KUBERNETES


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
    """Check pure planning and the boundary around host effects."""

    def test_base_recipe_is_complete_and_bound_to_concrete_slot(self):
        """Canonical software cannot inherit a broad or missing legacy recipe."""
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        recipe = runtime.qemu.BaseRecipe(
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
        with patch.object(runtime, "inspect") as inspect:
            with self.assertRaisesRegex(ValueError, "scoped base installer"):
                runtime.run(launch, bridge="br0", gateway="192.168.0.1",
                            reserved_ips=launch.addresses, libvirt_uid=999)
        inspect.assert_not_called()

    def test_canonical_base_metadata_hashes_the_same_recipe_passed_to_installer(self):
        """Cache receipt and exact slot callback consume the same reviewed recipe."""
        root = Path(__file__).resolve().parents[3]
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        playbooks = ("playbooks/resource_manager/k8s_base_install.yml",)
        recipe = runtime.qemu.BaseRecipe(playbooks, {"continuum_kubeversion": "1.27.0"})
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
            changed = dict(launch.config)
            changed["qemu_base_recipes"] = {
                name: qemu.BaseRecipe(playbooks, {"continuum_kubeversion": "1.27.1"}),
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
            "k8s": runtime.qemu.BaseRecipe((cloud,), {}),
            "endpoint": runtime.qemu.BaseRecipe((edge_client,), {}),
        }
        launch = runtime.plan(
            experiment, (HostCapacity("local", (3, 11)),), repo_root=Path("/source"),
            username="operator", base_recipes=recipes,
        )
        self.assertEqual(
            {name: recipe.playbooks for name, recipe in launch.config["qemu_base_recipes"].items()},
            {
                "base_cloud_kubernetes_np1_mm0_0_operator": (cloud,),
                "base_endpoint_np1_mm0_0_operator": (edge_client,),
            },
        )

    def test_stock_recipe_rejects_instrumented_binary_override_before_admission(self):
        """The stock pilot must never access the private binary archive."""
        experiment = _with_kubernetes(_experiment(Path("/allocation")))
        recipe = runtime.qemu.BaseRecipe(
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
                base_recipes={"k8s": runtime.qemu.BaseRecipe(recipe.playbooks, {})},
            )

    def test_changed_installer_inputs_prevent_canonical_ready_publication(self):
        """An installer change cannot produce a ready marker for different bytes."""
        qemu = runtime.qemu
        recipe = qemu.BaseRecipe(("playbooks/resource_manager/k8s_base_install.yml",), {})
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
            self.assertIn("conflict-uuid", " ".join(messages.output))
            self.assertTrue(image_path.is_dir())


def _domain(name, image_path):
    return ElementTree.fromstring(
        f"<domain><name>{name}</name><devices>"
        f"<disk type='file'><target dev='vda'/><source file='{image_path}/{name}.qcow2'/></disk>"
        f"<disk type='file'><target dev='vdb'/><source file='{image_path}/user_data_{name}.img'/>"
        "</disk></devices></domain>"
    )


def _with_kubernetes(experiment, vm_ids=(1, 2)):
    return replace(
        experiment,
        run=replace(experiment.run, targets=("infrastructure", "software")),
        software=(ModuleSelection(
            "k8s", KUBERNETES, Selector("cloud", ()), vm_ids,
            freeze({"kube_version": "v1.27.0"}), freeze({}),
        ),),
    )
