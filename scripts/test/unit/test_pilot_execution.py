"""Offline checks for the staged canonical local pilot coordinator."""

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from jinja2 import Environment
import yaml

from infrastructure.pinned_image_registry import OwnedRegistry
from infrastructure import pinned_image_registry, owned_registry
from infrastructure.oci_image_identity import BlobDescriptor, ImageIdentity, LeafManifest
from infrastructure.qemu.qemu import BaseRecipe
from input.configuration.runtime_receipt import ReceiptDurabilityError
from modules.infrastructure.qemu import runtime as qemu_runtime
from modules.infrastructure.qemu.placement import HostCapacity
from modules.infrastructure.qemu.deployment_state import (
    GuestAllocation,
    GuestBinding,
    OwnerWorkspace,
    write_state,
)
from modules.infrastructure.qemu.runtime import Deployment
from modules.pilot_execution import (
    _base_installer,
    _base_recipes,
    _trusted_ancestors,
    load_admission,
    run_pilot,
)
from input.configuration.resolved_lock import prepare_lock
from scripts.test.unit import test_owned_plan


@dataclass(frozen=True)
class SuccessfulBenchmark:
    """Fixture result returned only after benchmark success."""

    metric: str


class PilotExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.base = self.root / "qemu"
        self.base.mkdir(mode=0o711)
        self.evidence = self.root / "evidence"
        self.evidence.mkdir(mode=0o700)
        fixture = test_owned_plan.OwnedPlanTests()
        fixture.setUp()
        experiment = fixture._pinned_experiment()
        self.experiment = replace(
            experiment,
            provider=replace(experiment.provider, config={
                **experiment.provider.config, "base_path": str(self.base),
                "delete_on_exit": True, "netperf": False, "cpu_pin": False,
            }),
            infrastructure=replace(experiment.infrastructure, network=replace(
                experiment.infrastructure.network, emulation=False,
            )),
        )
        self.owners = (OwnerWorkspace("local", "runner", self.base),)
        guests = []
        for vm in self.experiment.infrastructure.resources:
            name = f"{vm.tier}{vm.vm_id}_runner"
            images = self.base / ".continuum/images"
            guests.append(GuestBinding(
                vm.vm_id, "local", "runner", name, str(UUID(int=vm.vm_id)),
                f"192.168.100.{vm.vm_id + 2}", images / f"{name}.qcow2",
                images / f"user_data_{name}.img",
            ))
        self.deployment = Deployment(
            self.owners,
            tuple(GuestAllocation(g.vm_id, g.owner_id, g.name, g.ip) for g in guests),
            tuple(guests), (), self.base / "ssh-key", self.base / "known-hosts",
        )
        self.reserved = {guest.ip for guest in guests} | {"192.168.90.2"}
        self.launch = Mock(addresses=frozenset(self.reserved))
        self.manifest = self.root / "flannel.yml"
        self.manifest.write_bytes(b"test fixture")
        self.regctl = self.root / "regctl"
        self.regctl.write_bytes(b"test binary")
        self.path = self.root / "admission.json"
        self.raw = {
            "schema_version": 1, "kind": "ContinuumPilotAdmission",
            "uid": os.geteuid(), "machine_id": Path("/etc/machine-id").read_text().strip(),
            "python": str(Path(sys.executable).resolve()), "base_path": str(self.base),
            "evidence_root": str(self.evidence), "bridge": "virbr0", "gateway": "192.168.100.1",
            "reserved_ips": sorted(self.reserved), "libvirt_uid": 1001, "registry_port": 5000,
            "max_declared_blob_bytes": 1000, "regctl": str(self.regctl),
            "flannel_manifest": str(self.manifest),
        }
        # The managed sandbox maps root-owned ancestors to nobody.
        ancestor_check = patch("modules.pilot_execution._trusted_ancestors")
        ancestor_check.start()
        self.addCleanup(ancestor_check.stop)
        self.write_admission()
        self.events = []
        self.registry = OwnedRegistry("127.0.0.1:5000", "127.0.0.1:5000", "a" * 64, True, "b" * 32)

    def write_admission(self):
        self.path.write_text(json.dumps(self.raw), encoding="utf-8")
        self.path.chmod(0o600)

    def test_admission_rejects_symlink_foreign_machine_and_public_mode(self):
        alias = self.root / "alias"
        alias.symlink_to(self.path)
        with self.assertRaises((OSError, ValueError)):
            load_admission(alias)
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            load_admission(self.path)
        self.raw["machine_id"] = "0" * 32
        self.write_admission()
        with self.assertRaisesRegex(ValueError, "machine"):
            load_admission(self.path)

    def test_admission_rejects_a_writable_untrusted_ancestor(self):
        self.root.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "untrusted ancestor"):
            _trusted_ancestors(self.root)

    def test_base_callback_writes_only_one_verified_slot_inventory(self):
        name = "base_cloud_kubernetes_fixture"
        address = "192.168.90.2"
        owner = Mock(base_names=[name], base_ips=[address])
        recipe = BaseRecipe(
            ("playbooks/resource_manager/k8s_base_install.yml",), {"registry_ip": ""}
        )
        launch = Mock(owner=owner, config={
            "qemu_base_recipes": {name: recipe},
            "ssh_key": "/private/key", "ssh_known_hosts_file": "/private/known_hosts",
        })
        install = _base_installer(launch, self.evidence)
        expected = []

        def capture(_playbook, path, aliases, known_hosts):
            expected.append(json.loads(path.read_bytes()))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(aliases, ("vm_1",))
            self.assertEqual(known_hosts, "/private/known_hosts")

        with patch("modules.pilot_execution.AnsibleRunner") as runner:
            runner.return_value.run_scoped_playbook.side_effect = capture
            with self.assertRaisesRegex(ValueError, "unadmitted"):
                install(owner, name, "192.168.90.3", recipe)
            runner.assert_not_called()
            install(owner, name, address, recipe)
        hosts = expected[0]["all"]["children"]["base_cloud"]["hosts"]
        self.assertEqual(set(hosts), {"vm_1"})
        self.assertEqual(hosts["vm_1"]["ansible_host"], address)
        self.assertEqual(list(self.evidence.iterdir()), [])

    def invoke(self, *, fail=None):
        @contextmanager
        def deploy(_launch, **kwargs):
            self.events.append("guard")
            self.assertEqual(kwargs["reserved_ips"], tuple(sorted(self.reserved)))
            if fail == "launch":
                raise RuntimeError("launch")
            self.events.append("deploy")
            yield self.deployment
            self.events.append("teardown")
            if fail in {"teardown", "both", "cleanup"}:
                raise RuntimeError("teardown")

        @contextmanager
        def registry(*_args):
            self.events.append("registry")
            yield self.registry
            self.events.append("close registry")
            if fail == "cleanup":
                raise RuntimeError("registry cleanup")

        @contextmanager
        def forwards(_registry, declarations, _staged, guests, **kwargs):
            targets = {vm_id for item in declarations for vm_id in item.target_vm_ids}
            self.assertEqual(set(guests), targets)
            self.assertEqual(set(kwargs["ssh_admissions"]), targets)
            self.events.append("forwards")
            yield Mock(spec=["assert_live"])
            self.events.append("close forwards")
            if fail == "cleanup":
                raise RuntimeError("forward cleanup")

        def verify(_deployment, vm_ids):
            self.events.append("sshd")
            return {vm_id: object() for vm_id in vm_ids}

        def benchmark(*_args):
            self.events.append("benchmark")
            if fail in {"benchmark", "both", "cleanup"}:
                raise RuntimeError("benchmark")
            return None if fail == "no result" else SuccessfulBenchmark("observed")

        def finalize(record):
            self.events.append("finalize")
            self.record = record
            return record.directory

        def preflight(*_args, **_kwargs):
            self.events.append("preflight")
            if fail == "preflight":
                raise ValueError("source pin")
            return object()

        def software(*_args, **_kwargs):
            self.events.append("software")
            if fail == "software":
                raise RuntimeError("software")

        def stage(*_args, **_kwargs):
            self.events.append("stage")
            return ()

        def cold_budget(*_args, **_kwargs):
            self.events.append("budget")
            if fail == "budget":
                raise ValueError("declared blob budget")

        def registry_preflight(_port):
            self.events.append("registry preflight")
            if fail == "registry preflight":
                raise ValueError("registry port unavailable")

        def save(*args):
            path = write_state(*args)
            if fail == "state sync" and args[-1].phase_completed == "benchmark":
                raise ReceiptDurabilityError("state replaced but directory sync failed")
            return path

        with ExitStack() as stack:
            prefix = "modules.pilot_execution."
            effects = {
                "resolve_experiment": Mock(return_value=self.experiment),
                "qemu_runtime.prepare": Mock(return_value=self.launch),
                "qemu_runtime.deploy": deploy,
                "RegctlTransport": Mock(return_value=ExitStack()),
                "preflight_pinned_images": preflight,
                "require_cold_blob_budget": cold_budget,
                "preflight_owned_registry": registry_preflight,
                "owned_registry": registry,
                "stage_pinned_images": stage,
                "registry_forwards": forwards,
                "execute_software": software,
                "_read_flannel": Mock(return_value=self.manifest.read_bytes()),
                "_base_installer": Mock(return_value=Mock()),
                "AnsibleRunner": Mock(),
                "write_state": save,
            }
            for name, effect in effects.items():
                stack.enter_context(patch(prefix + name, effect))
            return run_pilot(
                Path("experiment.yaml"), self.path, repo_root=self.root,
                attest_sshd=verify, run_benchmark=benchmark, finalize_result=finalize,
                benchmark_success_type=SuccessfulBenchmark,
            )

    def test_success_finalizes_only_after_forward_registry_and_guest_cleanup(self):
        result = self.invoke()
        self.assertEqual(
            self.events,
            ["preflight", "budget", "registry preflight", "guard", "deploy",
             "registry", "stage", "sshd", "forwards",
             "software", "benchmark", "close forwards", "close registry", "teardown", "finalize"],
        )
        self.assertEqual(self.record.cleanup, "verified")
        self.assertEqual(self.record.phase_completed, "benchmark")
        self.assertEqual(self.record.benchmark, SuccessfulBenchmark("observed"))
        self.assertRegex(self.record.lock_sha256, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(result, self.record.directory)
        self.assertEqual(
            (self.base / ".continuum/experiment_lock.json").read_bytes(),
            (result / "experiment_lock.json").read_bytes(),
        )
        state = json.loads((self.base / ".continuum/state.json").read_bytes())
        self.assertEqual(state["phase_completed"], "benchmark")

    def test_preflight_failure_precedes_any_effect(self):
        with self.assertRaisesRegex(ValueError, "source pin"):
            self.invoke(fail="preflight")
        self.assertEqual(self.events, ["preflight"])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_unqualified_pilot_topologies_are_rejected_before_transport(self):
        original = self.experiment
        resources = original.infrastructure.resources
        kube, endpoint = original.software
        for extra_worker in (True, False):
            with self.subTest(extra_worker=extra_worker):
                if extra_worker:
                    worker = next(vm for vm in resources if vm.tags.get("role") == "worker")
                    modified = resources + (replace(worker, vm_id=5, index_in_cluster=2),)
                    modules = replace(kube, assigned_vm_ids=kube.assigned_vm_ids + (5,)), endpoint
                    benchmark = replace(
                        original.benchmark,
                        assigned_vm_ids=original.benchmark.assigned_vm_ids + (5,),
                    )
                else:
                    modified = resources[:-1]
                    modules = kube, replace(endpoint, assigned_vm_ids=endpoint.assigned_vm_ids[:-1])
                    benchmark = original.benchmark
                self.experiment = replace(
                    original,
                    infrastructure=replace(original.infrastructure, resources=modified),
                    software=modules, benchmark=benchmark,
                )
                with self.assertRaisesRegex(ValueError, "one controller.*one worker.*two endpoints"):
                    self.invoke()
                self.assertEqual(self.events, [])
                self.assertEqual(list(self.evidence.iterdir()), [])

    def test_unsafe_invocation_mount_path_is_rejected_before_deployment(self):
        bad = self.root / "unsafe,evidence"
        bad.mkdir(mode=0o700)
        self.raw["evidence_root"] = str(bad)
        self.write_admission()
        with self.assertRaisesRegex(ValueError, "Unsafe registry mount path"):
            self.invoke()
        self.assertEqual(self.events, ["preflight", "budget", "registry preflight"])
        self.assertEqual(list(bad.iterdir()), [])

    def test_unsafe_known_hosts_option_path_is_rejected_before_transport(self):
        bad = self.root / "unsafe$base"
        bad.mkdir(mode=0o711)
        self.raw["base_path"] = str(bad)
        self.write_admission()
        self.experiment = replace(
            self.experiment,
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, "base_path": str(bad),
            }),
        )
        with self.assertRaisesRegex(ValueError, "known_hosts path"):
            self.invoke()
        self.assertEqual(self.events, [])

    def test_phase_and_teardown_failures_are_distinct(self):
        with self.assertRaisesRegex(RuntimeError, "benchmark"):
            self.invoke(fail="benchmark")
        self.assertEqual(self.record.cleanup, "verified")
        self.assertEqual(self.record.phase_completed, "software")
        self.assertIsNone(self.record.teardown_failure)

    def test_failed_software_keeps_infrastructure_receipt_and_skips_benchmark(self):
        with self.assertRaisesRegex(RuntimeError, "software"):
            self.invoke(fail="software")
        self.assertEqual(self.record.phase_completed, "infrastructure")
        self.assertEqual(self.record.cleanup, "verified")
        self.assertNotIn("benchmark", self.events)

    def test_teardown_failure_cannot_be_reported_as_success(self):
        with self.assertRaisesRegex(RuntimeError, "teardown"):
            self.invoke(fail="teardown")
        self.assertEqual(self.record.cleanup, "failed")
        self.assertEqual(self.record.phase_completed, "benchmark")
        self.assertIsNotNone(self.record.teardown_failure)

    def test_primary_error_survives_a_teardown_failure(self):
        with self.assertRaisesRegex(RuntimeError, "benchmark"):
            self.invoke(fail="both")
        self.assertEqual(self.record.cleanup, "failed")
        self.assertEqual(str(self.record.primary_failure), "benchmark")
        self.assertEqual(str(self.record.teardown_failure), "teardown")

    def test_pre_yield_launch_failure_is_reported_with_unverified_cleanup(self):
        with self.assertRaisesRegex(RuntimeError, "launch"):
            self.invoke(fail="launch")
        self.assertEqual(self.record.cleanup, "unverified")
        self.assertIsNone(self.record.phase_completed)
        self.assertNotIn("registry", self.events)

    def test_each_cleanup_runs_without_receiving_an_enclosing_phase_failure(self):
        with self.assertRaisesRegex(RuntimeError, "^benchmark$"):
            self.invoke(fail="cleanup")
        self.assertEqual(self.record.cleanup, "failed")
        self.assertEqual([name for name, _error in self.record.cleanup_failures],
                         ["forwards", "registry", "qemu"])
        self.assertEqual(self.events[-4:], ["close forwards", "close registry", "teardown", "finalize"])

    def test_untyped_benchmark_result_cannot_publish_benchmark_state(self):
        with self.assertRaisesRegex(ValueError, "benchmark.*success"):
            self.invoke(fail="no result")
        self.assertEqual(self.record.phase_completed, "software")
        self.assertIsNone(self.record.benchmark)

    def test_registry_readonly_preflight_checks_exact_image_and_port(self):
        with patch.object(owned_registry, "_check_image", return_value="image") as image, \
             patch.object(owned_registry, "_assert_port_available") as port:
            self.assertEqual(owned_registry.preflight_owned_registry(5000), "image")
        image.assert_called_once_with()
        port.assert_called_once_with(5000)

    def test_cold_budget_counts_unique_aliases_but_not_unique_source_images(self):
        declaration = prepare_lock(self.experiment).plan.phases[1].images[0]
        same_alias = replace(declaration, owner="other")
        other_alias = replace(declaration, local_name="other:1")
        identity = ImageIdentity(LeafManifest(
            declaration.source_manifest_digest,
            BlobDescriptor(declaration.expected_config_digest, 11, "config"),
            (BlobDescriptor("sha256:" + "b" * 64, 13, "layer"),),
        ), "linux/amd64")
        key = declaration.source_ref, declaration.platform, declaration.expected_config_digest
        batch = pinned_image_registry.PreparedImageBatch(
            (declaration, same_alias, other_alias), "missing", {key: identity}
        )
        self.assertEqual(
            pinned_image_registry.require_cold_blob_budget(batch, max_declared_blob_bytes=48), 48
        )
        with self.assertRaisesRegex(ValueError, "48 bytes"):
            pinned_image_registry.require_cold_blob_budget(batch, max_declared_blob_bytes=47)

    def test_cold_budget_and_registry_checks_precede_deployment(self):
        for phase, message in (
            ("budget", "declared blob budget"),
            ("registry preflight", "registry port unavailable"),
        ):
            with self.subTest(phase=phase):
                self.events.clear()
                with self.assertRaisesRegex(ValueError, message):
                    self.invoke(fail=phase)
                self.assertNotIn("deploy", self.events)
                self.assertEqual(list(self.evidence.iterdir()), [])

    def test_state_durability_error_keeps_last_confirmed_phase(self):
        with self.assertRaises(ReceiptDurabilityError):
            self.invoke(fail="state sync")
        self.assertEqual(self.record.phase_completed, "software")
        self.assertEqual(self.record.cleanup, "verified")
        observed = json.loads((self.base / ".continuum/state.json").read_bytes())
        self.assertEqual(observed["phase_completed"], "benchmark")

    def test_package_pin_is_only_for_stock_cloud_and_renders_exact_apt_names(self):
        recipes = _base_recipes(self.experiment, load_admission(self.path))
        key = "continuum_k8s_package_version"
        self.assertEqual(recipes["k8s-main"].variables[key], "1.27.0-2.1")
        self.assertNotIn(key, recipes["endpoint-runtime"].variables)
        launch = qemu_runtime.plan(
            self.experiment, (HostCapacity("local", tuple(range(16))),),
            repo_root=self.root, username="runner", base_recipes=recipes,
        )
        slots = launch.config["qemu_base_recipes"]
        cloud = next(recipe for name, recipe in slots.items() if name.startswith("base_cloud_"))
        self.assertEqual(cloud.variables[key], "1.27.0-2.1")
        endpoint = recipes["endpoint-runtime"]
        invalid = dict(recipes, **{
            "endpoint-runtime": replace(endpoint, variables={key: "1.27.0-2.1"}),
        })
        with self.assertRaisesRegex(ValueError, "stock Kubernetes package pin"):
            qemu_runtime._select_recipes(self.experiment, invalid)
        root = Path(__file__).resolve().parents[3]
        tasks = yaml.safe_load(
            (root / "roles/resource_manager/k8s_prereqs/tasks/main.yml").read_bytes()
        )
        install = next(task for task in tasks if task["name"] == "Install Kubernetes binaries")
        templates = [Environment().from_string(item) for item in install["ansible.builtin.apt"]["name"]]
        names = ["kubelet", "kubeadm", "kubectl"]
        self.assertEqual([template.render() for template in templates], names)
        self.assertEqual(
            [template.render(**{key: "1.27.0-2.1"}) for template in templates],
            [name + "=1.27.0-2.1" for name in names],
        )
