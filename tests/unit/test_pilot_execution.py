"""Offline checks for the staged canonical local pilot coordinator."""

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shutil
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
from modules.infrastructure.qemu import python_bootstrap
from tests.unit.test_scoped_software import python_proof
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
from modules import pilot_execution
from modules.benchmarks.execution import BenchmarkExecution
from input.configuration.resolved_lock import prepare_lock
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.descriptor_discovery import ModuleKind
from tests.unit import test_owned_plan
from tests.unit import test_ordinary_workload
from modules.runtime_dispatch import load_benchmark_runtime


@dataclass(frozen=True)
class SuccessfulBenchmark:
    """Fixture result returned only after benchmark success."""

    metric: str


class PilotExecutionTests(unittest.TestCase):
    def ordinary_endpoint(self, source_ref):
        """Build actual YAML for one endpoint; image pins are offline fixtures only."""
        fixture = test_ordinary_workload.OrdinaryWorkloadTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        environment = yaml.safe_load((Path(__file__).resolve().parents[2] /
            "configs/profiles/environment/local-qemu-delete-on-exit.yaml").read_bytes())
        environment["provider"]["config"]["base_path"] = str(self.base)
        environment_path = fixture.directory / "environment.yaml"
        environment_path.write_text(yaml.safe_dump(environment), encoding="utf-8")
        fixture.source["use"]["environment"] = str(environment_path)
        fixture.source["infrastructure"]["clusters"] = [
            fixture.source["infrastructure"]["clusters"][1],
        ]
        fixture.source["infrastructure"]["network"] = {
            "emulation": False, "wireless_preset": "4g", "overrides": {},
        }
        fixture.source["benchmark"]["config"]["image_pins"]["workload"]["source_ref"] = source_ref
        self.experiment = fixture.resolve()
        self.launch = qemu_runtime.plan(
            self.experiment, (HostCapacity("local", tuple(range(8))),),
            repo_root=Path(__file__).resolve().parents[2], username="runner",
            base_recipes=self.recipes(),
        )
        planned, = self.launch.guests
        images = self.base / ".continuum/images"
        guest = GuestBinding(
            planned.placement.resource.vm_id, "local", "runner", planned.name,
            str(UUID(int=1)), planned.ip, images / f"{planned.name}.qcow2",
            images / f"user_data_{planned.name}.img",
        )
        self.deployment = replace(self.deployment, bindings=(guest,), allocations=(
            GuestAllocation(guest.vm_id, guest.owner_id, guest.name, guest.ip),
        ))
        self.reserved = set(self.launch.addresses)
        self.raw["reserved_ips"] = sorted(self.reserved)
        self.raw.pop("flannel_manifest", None)
        self.manifest.unlink(missing_ok=True)
        self.write_admission()
        return fixture.directory / "experiment.yaml"

    def recipes(self):
        return {module.id: BaseRecipe((
            pilot_execution._BASE_PLAYBOOKS[module.descriptor.name],
            "playbooks/infrastructure/common_base_install.yml",
        ), dict(python_bootstrap.cache_identity())) for module in self.experiment.software}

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
        self.python_bundle = self.root / "guest-python.tar.gz"
        self.python_manifest = self.root / "guest-python.json"
        self.python_bundle.write_bytes(b"fixture bundle")
        self.python_manifest.write_bytes(b"fixture manifest")
        self.path = self.root / "admission.json"
        self.raw = {
            "schema_version": 1, "kind": "ContinuumPilotAdmission",
            "uid": os.geteuid(), "machine_id": Path("/etc/machine-id").read_text().strip(),
            "python": str(Path(sys.executable).resolve()), "base_path": str(self.base),
            "evidence_root": str(self.evidence), "bridge": "virbr0", "gateway": "192.168.100.1",
            "reserved_ips": sorted(self.reserved), "libvirt_uid": 1001, "registry_port": 5000,
            "max_declared_blob_bytes": 1000, "regctl": str(self.regctl),
            "flannel_manifest": str(self.manifest),
            "guest_python_bundle": str(self.python_bundle),
            "guest_python_manifest": str(self.python_manifest),
        }
        # The managed sandbox maps root-owned ancestors to nobody.
        ancestor_check = patch("modules.pilot_execution._trusted_ancestors")
        ancestor_check.start()
        self.addCleanup(ancestor_check.stop)
        self.write_admission()
        self.events = []
        self.registry = OwnedRegistry("127.0.0.1:5000", "127.0.0.1:5000", "a" * 64, True, "b" * 32)
        self.bundle = object()
        self.prepare_python = self.enterContext(patch.object(
            python_bootstrap, "prepare_bundle", return_value=self.bundle,
        ))
        self.python_events = []

        def installed(bundle, target, **kwargs):
            self.assertIs(bundle, self.bundle)
            self.python_events.append(target.name)
            guest = Mock(name=target.name)
            guest.name, guest.ip = target.name, target.ip
            return python_proof(guest)

        self.bootstrap_python = self.enterContext(patch.object(
            python_bootstrap, "bootstrap_guest", side_effect=installed,
        ))
        self.verify_python = self.enterContext(patch.object(
            python_bootstrap, "verify_guest", side_effect=installed,
        ))

    def retained_experiment(self, software=False):
        return replace(
            self.experiment, benchmark=None,
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, "delete_on_exit": False,
            }),
            run=replace(self.experiment.run, targets=("software",) if software else (
                "infrastructure",
            ), prepare_for_resume=not software,
                        required_prior_phase="infrastructure" if software else None),
        )

    def invoke_retained(self, *, software=False, fail=None, real_flannel=False):
        experiment = self.retained_experiment(software)
        if software:
            prior = self.retained_experiment()
            prepared = prepare_lock(prior)
            directory = self.base / ".continuum"
            directory.mkdir(mode=0o700)
            (directory / "experiment_lock.json").write_bytes(prepared.serialized)
            (directory / "experiment_lock.json").chmod(0o600)
            self.prior_state = pilot_execution.record_infrastructure(
                prior, prepared, self.owners, self.deployment.allocations,
                str(UUID(int=100)), self.deployment.bindings,
                pilot_execution.datetime.now(pilot_execution.timezone.utc),
            )
            write_state(prior, prepared, self.owners, self.deployment.allocations, self.prior_state)
            self.raw["reserved_ips"] = sorted(g.ip for g in self.deployment.bindings)
            self.write_admission()

        @contextmanager
        def deploy(*_args, **_kwargs):
            self.events.append("deploy")
            try:
                yield self.deployment
            except BaseException:
                self.events.append("rollback")
                if fail == "publication and rollback":
                    raise RuntimeError("rollback failed")
                raise
            self.events.append("retain")

        @contextmanager
        def retained(*_args, on_verified_exit, **_kwargs):
            self.events.append("admit")
            yield self.prior_state, self.deployment
            self.events.append("final identity")
            if fail == "identity":
                raise RuntimeError("final identity")
            on_verified_exit()
            self.events.append("retained exit")

        @contextmanager
        def resource(name):
            self.events.append(name)
            if fail == name + " enter":
                raise RuntimeError(name + " enter")
            yield self.registry if name == "registry" else Mock(spec=["assert_live"])
            self.events.append("close " + name)
            if fail in {name + " cleanup", "both"}:
                raise RuntimeError(name + " cleanup")

        def attest(*_args):
            self.assertTrue((self.base / ".continuum/phase_attempt.json").exists())
            self.events.append("sshd")
            return {}

        def execute(*_args, **_kwargs):
            self.events.append("software")
            if fail in {"software", "both"}:
                raise RuntimeError("software")

        def save(*args):
            if fail in {"publication", "publication and rollback"}:
                raise RuntimeError("publication failed")
            result = write_state(*args)
            if fail == "state sync" and args[-1].phase_completed == "software":
                raise ReceiptDurabilityError("state replaced but directory sync failed")
            return result

        with ExitStack() as stack:
            prefix = "modules.pilot_execution."
            for name, effect in {
                "resolve_experiment": Mock(return_value=experiment),
                "qemu_runtime.prepare": Mock(return_value=self.launch),
                "qemu_runtime.deploy": deploy,
                "qemu_runtime.admit_retained": retained,
                "qemu_runtime.admit_hosts": Mock(return_value=()),
                "RegctlTransport": Mock(return_value=ExitStack()),
                "preflight_pinned_images": Mock(return_value=object()),
                "require_cold_blob_budget": Mock(), "preflight_owned_registry": Mock(),
                "owned_registry": lambda *_args: resource("registry"),
                "registry_forwards": lambda *_args, **_kwargs: resource("forwards"),
                "stage_pinned_images": Mock(return_value=()),
                "execute_software": execute,
                "_read_flannel": Mock(return_value=b"fixture"),
                "AnsibleRunner": Mock(), "_base_installer": Mock(),
                "_base_recipes": Mock(side_effect=ValueError("base preflight"))
                if fail == "base preflight" else Mock(return_value=self.recipes()),
                "write_state": save,
            }.items():
                if name == "_read_flannel" and real_flannel:
                    continue
                stack.enter_context(patch(prefix + name, effect))
            return pilot_execution.run_retained_leg(
                "fixture.yaml", self.path, repo_root=self.root, attest_sshd=attest,
            )

    def test_retained_producer_has_only_infrastructure_and_no_synthetic_benchmark(self):
        result = self.invoke_retained()
        self.assertEqual(result.phase_completed, "infrastructure")
        self.assertEqual(result.guests, "intentionally-retained")
        self.assertEqual(self.events, ["deploy", "retain"])
        self.assertFalse(hasattr(result, "benchmark"))
        receipt = json.loads((result.directory / "retained_leg.json").read_bytes())
        self.assertEqual(receipt["same_source_revision"], "operator-precondition")
        self.assertNotIn("benchmark", receipt)
        self.assertEqual(self.python_events, [g.name for g in self.deployment.bindings])
        self.verify_python.assert_not_called()
        self.assertEqual(len(list(result.directory.glob("python-vm-*.json"))),
                         len(self.deployment.bindings))

    def test_python_bundle_rejection_precedes_transport_and_evidence(self):
        self.prepare_python.side_effect = ValueError("unadmitted Python bundle")
        with self.assertRaisesRegex(ValueError, "unadmitted Python bundle"):
            self.invoke()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_retained_python_verification_failure_creates_no_attempt_or_state_change(self):
        self.verify_python.side_effect = ValueError("Python identity changed")
        with self.assertRaisesRegex(RuntimeError, "Python identity changed") as failure:
            self.invoke_retained(software=True)
        self.assertFalse((self.base / ".continuum/phase_attempt.json").exists())
        self.assertEqual(self.events, ["admit"])
        completion = failure.exception.completion
        self.assertEqual(completion.phase_completed, "infrastructure")
        self.assertEqual(completion.uncertain_resources, (
            f"guest-python:{self.deployment.bindings[0].name}@{self.deployment.bindings[0].ip}",
        ))
        saved = json.loads((self.base / ".continuum/state.json").read_bytes())
        self.assertEqual(saved["phase_completed"], "infrastructure")
        self.assertEqual(saved["deployment_id"], self.prior_state.deployment_id)

    def test_partial_workload_bootstrap_preserves_primary_uncertainty_and_evidence(self):
        primary = KeyboardInterrupt("cancelled bootstrap")
        primary.add_note("original remote uncertainty")
        installed = self.bootstrap_python.side_effect
        failing = self.deployment.bindings[1]

        def cancel(bundle, target, **kwargs):
            if target.name == failing.name:
                raise primary
            return installed(bundle, target, **kwargs)

        self.bootstrap_python.side_effect = cancel
        with self.assertRaises(KeyboardInterrupt) as raised:
            self.invoke()
        self.assertIs(raised.exception, primary)
        self.assertEqual(primary.__notes__, ["original remote uncertainty"])
        self.assertIs(self.record.primary_failure, primary)
        self.assertEqual(self.record.uncertain_resources, (
            f"guest-python:{failing.name}@{failing.ip}",
        ))
        self.assertIsNone(self.record.phase_completed)
        self.assertNotIn("registry", self.events)
        self.assertIn("teardown", self.events)
        receipts = list(self.record.directory.glob("python-vm-*.json"))
        self.assertEqual(len(receipts), 1)
        row = json.loads(receipts[0].read_bytes())
        self.assertEqual(row["guest_binding"]["uuid"], self.deployment.bindings[0].uuid)
        self.assertEqual(row["installation"]["mapped_files"], [])
        self.assertFalse((self.base / ".continuum/state.json").exists())
        self.assertFalse((self.base / ".continuum/experiment_lock.json").exists())

    def test_module_recipe_cannot_supply_core_python_identity(self):
        prepared = prepare_lock(self.experiment)
        selection = self.experiment.software[0]
        owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
        for key, value in python_bootstrap.cache_identity().items():
            module = Mock()
            module.base_recipe.return_value = BaseRecipe((), {key: value})
            with (
                self.subTest(key=key),
                patch.object(pilot_execution, "load_software_runtimes",
                             return_value={owner: module}),
                self.assertRaisesRegex(ValueError, "reserved guest Python"),
            ):
                _base_recipes(self.experiment, prepared, load_admission(self.path),
                              repo_root=self.root)

    def test_retained_partial_verification_retains_success_without_starting_attempt(self):
        verify = self.verify_python.side_effect
        failing = self.deployment.bindings[1]

        def changed(bundle, target, **kwargs):
            if target.name == failing.name:
                raise ValueError("changed installation")
            return verify(bundle, target, **kwargs)

        self.verify_python.side_effect = changed
        with self.assertRaisesRegex(RuntimeError, "changed installation") as raised:
            self.invoke_retained(software=True)
        completion = raised.exception.completion
        self.assertEqual(len(list(completion.directory.glob("python-vm-*.json"))), 1)
        self.assertEqual(self.events, ["admit"])
        self.assertFalse((self.base / ".continuum/phase_attempt.json").exists())
        self.bootstrap_python.assert_not_called()

    def test_retained_images_use_the_original_prepared_intent_without_repreparing(self):
        experiment = self.retained_experiment()
        prepared = prepare_lock(experiment)
        software, = (phase for phase in prepared.plan.phases if phase.phase == "software")
        with patch.object(pilot_execution, "prepare_lock") as prepare:
            producer, images = pilot_execution._retained_plan(
                experiment, prepared, load_admission(self.path),
            )
        self.assertTrue(producer)
        self.assertIs(images, software.images)
        prepare.assert_not_called()

    def test_retained_base_preflight_rejection_precedes_effects_and_attempts(self):
        for software in (False, True):
            with self.subTest(software=software):
                with self.assertRaisesRegex(ValueError, "base preflight"):
                    self.invoke_retained(software=software, fail="base preflight")
                self.assertEqual(self.events, [])
                self.assertEqual(list(self.evidence.iterdir()), [])
                self.assertFalse((self.base / ".continuum/phase_attempt.json").exists())

    def test_producer_publication_failure_reaches_rollback_and_preserves_primary(self):
        with self.assertRaisesRegex(RuntimeError, "publication failed") as failure:
            self.invoke_retained(fail="publication and rollback")
        self.assertEqual(self.events, ["deploy", "rollback"])
        completion = failure.exception.completion
        self.assertEqual(str(completion.primary_failure), "publication failed")
        self.assertEqual(str(completion.cleanup_failures[0][1]), "rollback failed")
        self.assertEqual(completion.uncertain_resources, ("qemu-rollback",))
        self.assertEqual(completion.guests, "unverified")
        self.assertIsNone(completion.phase_completed)

    def test_retained_software_attempt_completes_after_inner_cleanup_and_final_identity(self):
        result = self.invoke_retained(software=True)
        self.assertEqual(result.phase_completed, "software")
        self.assertEqual(self.events, ["admit", "sshd", "registry", "forwards", "software",
                                       "close forwards", "close registry", "final identity",
                                       "retained exit"])
        self.assertTrue((self.base / ".continuum/phase_attempt_completed.json").exists())
        self.assertTrue((result.directory / "predecessor_lock.json").is_file())

    def test_retained_software_failure_and_cleanup_cannot_publish_completion(self):
        with self.assertRaisesRegex(RuntimeError, "software") as failure:
            self.invoke_retained(software=True, fail="both")
        self.assertEqual(len(failure.exception.completion.cleanup_failures), 2)
        self.assertFalse((self.base / ".continuum/phase_attempt_completed.json").exists())
        self.assertTrue((self.base / ".continuum/phase_attempt.json").exists())
        self.assertNotIn("final identity", self.events)

    def test_retained_post_body_identity_failure_leaves_started_attempt(self):
        with self.assertRaisesRegex(RuntimeError, "final identity"):
            self.invoke_retained(software=True, fail="identity")
        self.assertFalse((self.base / ".continuum/phase_attempt_completed.json").exists())
        self.assertTrue((self.base / ".continuum/phase_attempt.json").exists())

    def test_retained_state_sync_uncertainty_keeps_last_confirmed_phase(self):
        with self.assertRaisesRegex(RuntimeError, "directory sync") as failure:
            self.invoke_retained(software=True, fail="state sync")
        self.assertEqual(failure.exception.completion.phase_completed, "infrastructure")
        self.assertTrue((self.base / ".continuum/phase_attempt.json").exists())
        self.assertFalse((self.base / ".continuum/phase_attempt_completed.json").exists())

    def test_uncertain_registry_entry_does_not_complete_or_claim_cleanup(self):
        with self.assertRaisesRegex(RuntimeError, "registry enter") as failure:
            self.invoke_retained(software=True, fail="registry enter")
        self.assertEqual(failure.exception.completion.cleanup, "unverified")
        self.assertEqual(failure.exception.completion.uncertain_resources, ("registry",))
        self.assertNotIn("final identity", self.events)

    def test_retained_wrong_topology_fails_before_transport_or_evidence(self):
        self.experiment = replace(self.experiment, infrastructure=replace(
            self.experiment.infrastructure,
            resources=self.experiment.infrastructure.resources[:-1],
        ))
        with self.assertRaisesRegex(ValueError, "one controller"):
            self.invoke_retained()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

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

    def test_pilot_routes_retained_legs_with_one_resolved_experiment(self):
        for targets in (("infrastructure",), ("software",)):
            with self.subTest(targets=targets):
                experiment = replace(self.experiment, run=replace(
                    self.experiment.run, targets=targets,
                ))
                prepared = Mock(experiment=experiment)
                with (
                    patch.object(pilot_execution, "resolve_experiment", return_value=experiment)
                    as resolve,
                    patch.object(pilot_execution, "prepare_lock", return_value=prepared) as prepare,
                    patch.object(pilot_execution, "_run_retained_experiment", create=True)
                    as retained,
                    patch.object(pilot_execution, "load_admission") as admission,
                    patch("modules.runtime_dispatch.load_benchmark_runtime") as load,
                ):
                    result = run_pilot(
                        "case.yaml", "admission.json", repo_root=self.root,
                        attest_sshd=Mock(),
                    )
                self.assertIs(result, retained.return_value)
                resolve.assert_called_once_with("case.yaml")
                prepare.assert_called_once_with(experiment)
                self.assertEqual(retained.call_args.args, (experiment, prepared, "admission.json"))
                admission.assert_not_called()
                load.assert_not_called()

    def test_partial_callbacks_fail_before_resolution(self):
        for callback in ("run_benchmark", "finalize_result", "benchmark_success_type"):
            with (
                self.subTest(callback=callback),
                patch.object(pilot_execution, "resolve_experiment") as resolve,
                patch.object(pilot_execution, "_run_retained_experiment") as retained,
                self.assertRaisesRegex(ValueError, "callback"),
            ):
                run_pilot(
                    "case.yaml", "admission.json", repo_root=self.root,
                    attest_sshd=Mock(), **{callback: Mock()},
                )
            resolve.assert_not_called()
            retained.assert_not_called()

    def test_installed_runtime_uses_the_single_prepared_lock_before_effects(self):
        prepared = prepare_lock(self.experiment)
        binding = Mock()
        with (
            patch.object(pilot_execution, "resolve_experiment", return_value=self.experiment)
            as resolve,
            patch.object(pilot_execution, "prepare_lock", return_value=prepared) as prepare,
            patch("modules.runtime_dispatch.load_benchmark_runtime", return_value=binding)
            as load,
            patch.object(pilot_execution, "load_admission",
                         side_effect=ValueError("stop before host effects")) as admission,
            self.assertRaisesRegex(ValueError, "stop before host effects"),
        ):
            run_pilot(
                "case.yaml", "admission.json", repo_root=self.root, attest_sshd=Mock(),
            )
        resolve.assert_called_once_with("case.yaml")
        prepare.assert_called_once_with(self.experiment)
        load.assert_called_once_with(prepared, repo_root=self.root)
        admission.assert_called_once_with("admission.json")
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_installed_runtime_rejection_precedes_host_effects(self):
        with (
            patch.object(pilot_execution, "resolve_experiment", return_value=self.experiment),
            patch("modules.runtime_dispatch.load_benchmark_runtime",
                  side_effect=ValueError("runtime preflight")),
            patch.object(pilot_execution, "load_admission") as admission,
            self.assertRaisesRegex(ValueError, "runtime preflight"),
        ):
            run_pilot(
                "case.yaml", "admission.json", repo_root=self.root, attest_sshd=Mock(),
            )
        admission.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_admission_rejects_a_writable_untrusted_ancestor(self):
        self.root.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "untrusted ancestor"):
            _trusted_ancestors(self.root)

    def test_base_callback_writes_only_one_verified_slot_inventory(self):
        name = "base_cloud_kubernetes_fixture"
        address = "192.168.90.2"
        owner = Mock(base_names=[name], base_ips=[address])
        recipe = BaseRecipe(
            ("playbooks/resource_manager/k8s_base_install.yml",
             "playbooks/infrastructure/common_base_install.yml"), {"registry_ip": ""}
        )
        launch = Mock(owner=owner, config={
            "qemu_base_recipes": {name: recipe},
            "ssh_key": "/private/key", "ssh_known_hosts_file": "/private/known_hosts",
        })
        install = _base_installer(launch, self.evidence, self.bundle, pilot_execution._Progress())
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
        self.assertEqual(len(expected), 2)
        self.assertEqual(expected[0], expected[1])
        self.assertIs(expected[0]["all"]["vars"]["continuum_enable_mahimahi"], False)
        self.assertNotIn("continuum_common_base_hosts", expected[0]["all"]["vars"])
        hosts = expected[0]["all"]["children"]["base"]["children"]["base_cloud"]["hosts"]
        self.assertEqual(set(hosts), {"vm_1"})
        self.assertEqual(hosts["vm_1"]["ansible_host"], address)
        self.assertEqual(hosts["vm_1"]["ansible_python_interpreter"],
                         f"/home/{name}/.continuum/python/"
                         + python_bootstrap.cache_identity()["continuum_guest_python_artifact_sha256"]
                         + "/ansible-python")
        self.assertEqual(len(list(self.evidence.glob("python-base-*.json"))), 1)

    def invoke(self, *, fail=None, installed_runtime=False, source=None, cli=False,
               real_flannel=False):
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
            self.forward_context = Mock(spec=["assert_live"])
            yield self.forward_context
            self.events.append("close forwards")
            if fail == "cleanup":
                raise RuntimeError("forward cleanup")

        def verify(_deployment, vm_ids):
            self.events.append("sshd")
            return {vm_id: object() for vm_id in vm_ids}

        def benchmark(*_args):
            self.events.append("benchmark")
            self.assertIs(_args[0], self.selected_prepared.experiment)
            self.assertIs(_args[1], self.selected_prepared.plan)
            self.assertIs(_args[2], self.deployment)
            self.assertIs(_args[4], self.staged)
            self.assertIs(_args[5], self.forward_context)
            if fail in {"benchmark", "both", "cleanup"}:
                raise RuntimeError("benchmark")
            if installed_runtime:
                return BenchmarkExecution(
                    self.experiment.benchmark.descriptor.name, {}, (), {}, (), (), {}, {},
                    "passed", None,
                    "verified", None,
                )
            return None if fail == "no result" else SuccessfulBenchmark("observed")

        def finalize(record):
            self.events.append("finalize")
            self.record = record
            return record.directory

        def preflight(*_args, **_kwargs):
            self.events.append("preflight")
            self.assertEqual(tuple(_args[0]), self.selected_prepared.plan.image_declarations)
            if fail == "preflight":
                raise ValueError("source pin")
            self.image_batch = object()
            return self.image_batch

        def software(*_args, **_kwargs):
            self.events.append("software")
            self.assertIs(_args[0], self.selected_prepared.experiment)
            self.assertIs(_args[1], self.selected_prepared.plan)
            self.assertEqual(_args[2], self.deployment.bindings)
            self.assertIs(_kwargs["staged_images"], self.staged)
            self.assertIs(_kwargs["forwards"], self.forward_context)
            self.assertEqual(_kwargs["flannel_source"],
                             b"test fixture" if self.manifest.exists() else None)
            if fail == "software":
                raise RuntimeError("software")

        def stage(*_args, **_kwargs):
            self.events.append("stage")
            self.assertIs(_args[0], self.image_batch)
            self.staged = ()
            return self.staged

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
                "_read_flannel": Mock(return_value=b"test fixture"),
                "_base_installer": Mock(return_value=Mock()),
                "_base_recipes": Mock(side_effect=ValueError("base preflight"))
                if fail == "base preflight" else Mock(return_value=self.recipes()),
                "AnsibleRunner": Mock(),
                "write_state": save,
            }
            for name, effect in effects.items():
                if name == "resolve_experiment" and source is not None:
                    continue
                if name == "_read_flannel" and real_flannel:
                    continue
                stack.enter_context(patch(prefix + name, effect))
            def selected_runtime(prepared, **kwargs):
                self.selected_prepared = prepared
                selected = load_benchmark_runtime(prepared, **kwargs)
                return replace(selected, run_benchmark=benchmark, finalize_result=finalize)
            self.runtime_load = stack.enter_context(patch(
                "modules.runtime_dispatch.load_benchmark_runtime", side_effect=selected_runtime,
            ))
            callbacks = {
                "run_benchmark": benchmark, "finalize_result": finalize,
                "benchmark_success_type": SuccessfulBenchmark,
            }
            if installed_runtime:
                callbacks = {}
            if cli:
                import continuum
                stack.enter_context(patch(
                    "modules.infrastructure.qemu.sshd_admission.attest_sshd", side_effect=verify,
                ))
                stack.enter_context(patch.dict(os.environ, {
                    "CONTINUUM_PILOT_ADMISSION": str(self.path),
                }))
                return continuum.cli([str(source)])
            return run_pilot(
                source or Path("experiment.yaml"), self.path,
                repo_root=Path(__file__).resolve().parents[2],
                attest_sshd=verify, **callbacks,
            )

    def test_installed_runtime_callbacks_execute_and_finalize_after_cleanup(self):
        result = self.invoke(installed_runtime=True)
        self.assertIs(type(self.record.benchmark), BenchmarkExecution)
        self.assertEqual(self.record.cleanup, "verified")
        self.assertEqual(self.record.phase_completed, "benchmark")
        self.assertEqual(result, self.record.directory)
        self.assertEqual(self.events[-5:], [
            "benchmark", "close forwards", "close registry", "teardown", "finalize",
        ])

    def test_one_endpoint_ordinary_coordinator_keeps_owned_context_and_optional_assets(self):
        for repository in ("docker.io/redplanet00/ordinary-fixture", "docker.io/library/busybox"):
            with self.subTest(repository=repository):
                self.events.clear()
                source = self.ordinary_endpoint(repository + "@sha256:" + "a" * 64)
                with patch.object(pilot_execution, "_read_flannel") as read:
                    result = self.invoke(installed_runtime=True, source=source)
                read.assert_not_called()
                self.runtime_load.assert_called_once()
                self.assertEqual(len(self.selected_prepared.experiment.infrastructure.resources), 1)
                self.assertEqual(self.record.benchmark.procedure_id, "ordinary_workload")
                self.assertEqual(self.record.cleanup, "verified")
                self.assertEqual(self.record.phase_completed, "benchmark")
                state = json.loads((self.base / ".continuum/state.json").read_bytes())
                self.assertEqual(state["phase_completed"], "benchmark")
                self.assertEqual((result / "experiment_lock.json").read_bytes(),
                                 self.selected_prepared.serialized)
                self.assertEqual(self.events[-5:], [
                    "benchmark", "close forwards", "close registry", "teardown", "finalize",
                ])
                # The next fixture gets a fresh, empty allocation as admission requires.
                shutil.rmtree(self.base / ".continuum")

    def test_optional_flannel_schema_is_strict_and_preserves_existing_receipts(self):
        self.assertEqual(load_admission(self.path).flannel_manifest, self.manifest)
        for value in (None,):
            self.raw["flannel_manifest"] = value
            self.write_admission()
            self.assertIsNone(load_admission(self.path).flannel_manifest)
        del self.raw["flannel_manifest"]
        self.write_admission()
        self.assertIsNone(load_admission(self.path).flannel_manifest)
        for value in (False, 3, [], {}, "relative"):
            with self.subTest(value=value):
                self.raw["flannel_manifest"] = value
                self.write_admission()
                with self.assertRaisesRegex(ValueError, "flannel_manifest"):
                    load_admission(self.path)
        self.raw.pop("flannel_manifest")
        self.raw["unexpected"] = None
        self.write_admission()
        with self.assertRaisesRegex(ValueError, "schema or fields"):
            load_admission(self.path)

    def test_kubernetes_missing_or_wrong_flannel_stops_before_transport(self):
        for retained in (False, True):
            for missing in (False, True):
                with self.subTest(retained=retained, missing=missing):
                    self.raw["flannel_manifest"] = None if missing else str(self.manifest)
                    self.write_admission()
                    with self.assertRaisesRegex(ValueError, "flannel_manifest|Flannel"):
                        if retained:
                            self.invoke_retained(real_flannel=True)
                        else:
                            self.invoke(real_flannel=True)
                    self.assertEqual(self.events, [])

    def test_provider_recipe_validation_rejects_before_image_transport(self):
        with patch.object(qemu_runtime, "validate_request", side_effect=ValueError("pure QEMU")):
            with self.assertRaisesRegex(ValueError, "pure QEMU"):
                self.invoke()
        self.assertEqual(self.events, [])

    def test_unreviewed_recipe_rejects_before_transport_without_host_probe(self):
        recipes = self.recipes()
        owner = next(iter(recipes))
        recipes[owner] = BaseRecipe(("unreviewed.yml",), python_bootstrap.cache_identity())
        with (
            patch.object(self, "recipes", return_value=recipes),
            patch.object(qemu_runtime, "admit_hosts") as admit,
            self.assertRaisesRegex(ValueError, "must use"),
        ):
            self.invoke()
        admit.assert_not_called()
        self.assertEqual(self.events, [])

    def test_missing_ordinary_pin_rejects_before_runtime_or_transport(self):
        source = self.ordinary_endpoint("docker.io/library/busybox@sha256:" + "a" * 64)
        document = yaml.safe_load(source.read_bytes())
        del document["benchmark"]["config"]["image_pins"]
        source.write_text(yaml.safe_dump(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "image_pins"):
            self.invoke(installed_runtime=True, source=source)
        self.runtime_load.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_fresh_software_only_still_rejects_without_benchmark_loading(self):
        experiment = replace(self.retained_experiment(software=True), run=replace(
            self.retained_experiment(software=True).run, required_prior_phase=None,
        ))
        with (
            patch.object(pilot_execution, "resolve_experiment", return_value=experiment),
            patch("modules.runtime_dispatch.load_benchmark_runtime") as load,
            patch.object(pilot_execution, "RegctlTransport") as transport,
            self.assertRaisesRegex(ValueError, "exact infrastructure preparation or software resume"),
        ):
            run_pilot("case.yaml", self.path, repo_root=Path(__file__).resolve().parents[2],
                      attest_sshd=Mock())
        load.assert_not_called()
        transport.assert_not_called()

    def test_success_finalizes_only_after_forward_registry_and_guest_cleanup(self):
        result = self.invoke()
        self.runtime_load.assert_called_once()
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

    def test_base_preflight_rejection_precedes_transport_and_guest_effects(self):
        with self.assertRaisesRegex(ValueError, "base preflight"):
            self.invoke(fail="base preflight")
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_module_base_recipe_receives_exact_selection_and_rejects_untyped_output(self):
        prepared = prepare_lock(self.experiment)
        selection = self.experiment.software[0]
        owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
        runtime = Mock()
        runtime.base_recipe.return_value = object()
        admission = load_admission(self.path)
        with (
            patch.object(pilot_execution, "load_software_runtimes", return_value={owner: runtime})
            as load,
            self.assertRaisesRegex(ValueError, "typed QEMU base recipe"),
        ):
            _base_recipes(self.experiment, prepared, admission, repo_root=self.root)
        load.assert_called_once_with(self.experiment, prepared.plan, repo_root=self.root)
        runtime.base_recipe.assert_called_once_with(
            selection, f"127.0.0.1:{admission.registry_port}",
        )
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_state_durability_error_keeps_last_confirmed_phase(self):
        with self.assertRaises(ReceiptDurabilityError):
            self.invoke(fail="state sync")
        self.assertEqual(self.record.phase_completed, "software")
        self.assertEqual(self.record.cleanup, "verified")
        observed = json.loads((self.base / ".continuum/state.json").read_bytes())
        self.assertEqual(observed["phase_completed"], "benchmark")

    def test_package_pin_is_only_for_stock_cloud_and_renders_exact_apt_names(self):
        prepared = prepare_lock(self.experiment)
        root = Path(__file__).resolve().parents[2]
        with patch.object(
            pilot_execution, "load_software_runtimes",
            wraps=pilot_execution.load_software_runtimes,
        ) as load:
            recipes = _base_recipes(
                self.experiment, prepared, load_admission(self.path), repo_root=root,
            )
        load.assert_called_once_with(self.experiment, prepared.plan, repo_root=root)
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
            "endpoint-runtime": replace(endpoint, variables={
                **endpoint.variables, key: "1.27.0-2.1",
            }),
        })
        with self.assertRaisesRegex(ValueError, "stock Kubernetes package pin"):
            qemu_runtime._select_recipes(self.experiment, invalid)
        root = Path(__file__).resolve().parents[2]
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
