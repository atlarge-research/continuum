"""Offline pilot inputs and inert effects shared by coordinator, CLI and runner tests."""

from contextlib import contextmanager, ExitStack, redirect_stdout
from dataclasses import dataclass, replace
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import yaml

import continuum
from infrastructure.oci_image_identity import BlobDescriptor, ImageIdentity, LeafManifest
from infrastructure.pinned_image_registry import OwnedRegistry, StagedImage
from infrastructure.qemu.qemu import BaseRecipe
from infrastructure.registry_forwarding import RegistryForwards, _assigned_images
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import (
    ReceiptDurabilityError, canonical_json, write_private_receipt,
)
from modules import pilot_execution
from modules.benchmarks.execution import BenchmarkExecution
from modules.infrastructure.qemu import python_bootstrap
from modules.infrastructure.qemu import runtime as qemu_runtime
from modules.infrastructure.qemu.deployment_state import (
    GuestAllocation,
    GuestBinding,
    OwnerWorkspace,
    write_state,
)
from modules.infrastructure.qemu.placement import HostCapacity
from modules.infrastructure.qemu.runtime import Deployment
from modules.pilot_execution import PilotAdmission, _base_recipes, run_pilot
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.scoped_software_fixtures import (
    flannel_fixture as _flannel_fixture, kubernetes_pods, node, python_proof,
)
from tests.unit.workload_fixtures import OrdinaryWorkload, pinned_classification


def successful_play():
    """Return fresh native play output for one admitted guest."""
    return (["PLAY RECAP ****",
             "vm_1 : ok=1 changed=0 unreachable=0 failed=0 skipped=0 rescued=0 ignored=0"], [])


@dataclass(frozen=True)
class SuccessfulBenchmark:
    """Fixture result returned only after benchmark success."""

    metric: str


def pilot_case(owner):
    """Start an isolated pilot fixture and unwind its patches with the owning test."""
    case = PilotCase()
    owner.addCleanup(case.doCleanups)
    case.setUp()
    return case


class PilotCase(unittest.TestCase):
    """Provide temporary inputs and observable substitutes for host operations."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cli_paths = {}
        self.continuation = None
        self.base = self.root / "qemu"
        self.base.mkdir(mode=0o711)
        self.evidence = self.base.with_name(self.base.name + '-results')
        self.evidence.mkdir(mode=0o700)
        experiment = pinned_classification()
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
        self.enterContext(patch(
            "infrastructure.pinned_image_registry.REGCTL_SHA256",
            hashlib.sha256(self.regctl.read_bytes()).hexdigest(),
        ))
        self.python_bundle = self.root / "guest-python.tar.gz"
        self.python_manifest = self.root / "guest-python.json"
        self.python_bundle.write_bytes(b"fixture bundle")
        self.python_manifest.write_bytes(b"fixture manifest")
        self.bundle = object()
        self.admission = PilotAdmission(
            uid=os.geteuid(), machine_id=Path("/etc/machine-id").read_text(encoding="utf-8").strip(),
            python=Path(sys.executable).resolve(), base_path=self.base,
            evidence_root=self.evidence, bridge="virbr0", gateway="192.168.100.1",
            reserved_ips=tuple(sorted(self.reserved)), libvirt_uid=1001, registry_port=5000,
            max_declared_blob_bytes=1000, regctl=self.regctl, flannel_manifest=self.manifest,
            python_bundle=self.bundle, base_recipes={},
        )
        # The managed sandbox maps root-owned ancestors to nobody.
        ancestor_check = patch("modules.pilot_execution._trusted_ancestors")
        ancestor_check.start()
        self.addCleanup(ancestor_check.stop)
        self.events = []
        self.registry = OwnedRegistry("127.0.0.1:5000", "127.0.0.1:5000", "a" * 64, True, "b" * 32)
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

    def tools(self, *names):
        """Return the requested file locations for a composed environment."""
        paths = {
            'guest_python_bundle': self.python_bundle,
            'guest_python_manifest': self.python_manifest,
            'regctl': self.regctl, 'flannel_manifest': self.manifest,
        }
        return {name: str(paths[name]) for name in names}

    def fresh_case(self, *, software=False, delete=True, network=False, replay=False):
        """Resolve actual positional YAML without a benchmark or legacy configuration."""
        from input.configuration.resolve_experiment import resolve_experiment
        network = network or replay
        repo = Path(__file__).resolve().parents[2]
        environment = yaml.safe_load((repo / 'configs/profiles/environment/local-qemu.yaml')
                                     .read_bytes())
        environment['provider']['config'].update(
            base_path=str(self.base), delete_on_exit=delete, netperf=network,
            tools=self.tools('guest_python_bundle', 'guest_python_manifest'),
        )
        environment_path = self.root / 'environment.yaml'
        environment_path.write_text(yaml.safe_dump(environment))
        profile = self.root / 'software.yaml'
        profile.write_text(yaml.safe_dump({'schema_version': 1, 'kind': 'ContinuumSoftware',
            'software': {'modules': [{'id': 'endpoint', 'type': 'endpoint_runtime',
                'assign_to': {'match': {'tier': 'endpoint'}}, 'config': {}}] if software else []}}))
        source = self.root / 'fresh.yaml'
        source.write_text(yaml.safe_dump({'schema_version': 1, 'kind': 'ContinuumExperiment',
            'use': {'environment': str(environment_path), 'software': str(profile)},
            'run': {'targets': ['infrastructure', 'software'] if software else ['infrastructure']},
            'infrastructure': {'clusters': [{'id': tier + '-1', 'tier': tier,
                'resources': {'vms': {'count': 1, 'spec': {'cores': 2, 'memory_gb': 2,
                                                         'cpu_quota': 1.0}}}}
                for tier in ('cloud', 'edge', 'endpoint')],
                'network': {'emulation': network, 'wireless_preset':
                    '4g_us_verizon_mahimahi' if replay else '4g', 'overrides': {}}}}))
        self.experiment = resolve_experiment(source)
        self.launch = qemu_runtime.plan(self.experiment, (HostCapacity('local', tuple(range(8))),),
                                       repo_root=repo, username='runner', base_recipes=self.recipes())
        images = self.base / '.continuum/images'
        guests = tuple(GuestBinding(g.placement.resource.vm_id, 'local', 'runner', g.name,
            str(UUID(int=g.placement.resource.vm_id)), g.ip, images / f'{g.name}.qcow2',
            images / f'user_data_{g.name}.img') for g in self.launch.guests)
        self.deployment = replace(self.deployment, bindings=guests, allocations=tuple(
            GuestAllocation(g.vm_id, g.owner_id, g.name, g.ip) for g in guests))
        self.reserved = set(self.launch.addresses)
        self.admission = replace(
            self.admission, reserved_ips=tuple(sorted(self.reserved)), flannel_manifest=None,
        )
        self.manifest.unlink(missing_ok=True)
        self.fresh_native = True
        return source

    def ordinary_endpoint(self, source_ref):
        """Build actual YAML for one endpoint; image pins are offline fixtures only."""
        fixture = OrdinaryWorkload(self)
        environment = yaml.safe_load((Path(__file__).resolve().parents[2] /
            "configs/profiles/environment/local-qemu-delete-on-exit.yaml").read_bytes())
        environment["provider"]["config"]["base_path"] = str(self.base)
        environment_path = fixture.write_yaml("environment.yaml", environment)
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
        self.admission = replace(
            self.admission, reserved_ips=tuple(sorted(self.reserved)), flannel_manifest=None,
        )
        self.manifest.unlink(missing_ok=True)
        return fixture.directory / "experiment.yaml"

    def recipes(self):
        """Bind each selected software module to its base playbooks and Python cache."""
        return {module.id: BaseRecipe((
            pilot_execution._BASE_PLAYBOOKS[module.descriptor.name],
            "playbooks/infrastructure/common_base_install.yml",
        ), dict(python_bootstrap.cache_identity())) for module in self.experiment.software}

    def admitted(self, experiment, *, prepared, repo_root, **_options):
        """Stand in for host observation while keeping the selected base recipes."""
        recipes = pilot_execution._base_recipes(experiment, prepared, repo_root=repo_root)
        return replace(self.admission, base_recipes=recipes)

    def invoke(self, *, fail=None, installed_runtime=False, source=None, cli=False,
               real_flannel=False):
        """Run the selected coordinator route with recorded host effects."""
        phase_only = self.experiment.benchmark is None and 'infrastructure' in (
            self.experiment.run.targets) and not self.experiment.run.prepare_for_resume
        self.staged, self.forward_context = (), None
        actual_software = pilot_execution.execute_software

        @contextmanager
        def deploy(_launch, **kwargs):
            self.events.append("guard")
            self.assertEqual(kwargs["reserved_ips"], tuple(sorted(self.reserved)))
            if fail == "launch":
                raise RuntimeError("launch")
            self.events.append("deploy")
            if not self.deployment.known_hosts.exists():
                write_private_receipt(self.deployment.known_hosts, b'public fixture pins\n', 'pins')
            try:
                if hasattr(self, 'network_capture_data'):
                    capture = self.base / '.continuum/network_validation.json'
                    capture.parent.mkdir(mode=0o700, exist_ok=True)
                    write_private_receipt(capture, self.network_capture_data, 'network fixture')
                    self.deployment = replace(self.deployment, network_validation_path=capture)
                if hasattr(self, 'replay_capture_data'):
                    write_private_receipt(self.base/'.continuum/replay_validation.json',
                        canonical_json({'schema_version': 1, 'status': 'complete',
                                        'cleanup': 'unverified'})+b'\n', 'pre-stop replay fixture')
                yield self.deployment
            except BaseException as error:
                self.rollback_primary = error
                self.events.append('rollback')
                if fail == 'both' or getattr(self, 'fail_rollback', False):
                    raise RuntimeError('rollback') from error
                raise
            finally:
                if (self.deployment.known_hosts.exists()
                    and self.deployment.known_hosts.read_bytes() == b'public fixture pins\n'):
                    self.deployment.known_hosts.unlink()
            self.events.append("teardown")
            if hasattr(self, 'replay_capture_data'):
                write_private_receipt(self.base/'.continuum/replay_validation.json',
                                      self.replay_capture_data, 'final replay fixture')
            if getattr(self, 'remove_network_snapshot', False):
                for snapshot in self.evidence.glob('*/network_validation.json'):
                    snapshot.unlink()
            if fail in {"teardown", "both", "cleanup"}:
                raise RuntimeError("teardown")

        @contextmanager
        def registry(*_args):
            self.events.append("registry")
            yield self.registry
            self.events.append("close registry")
            if fail == "cleanup" or getattr(self, 'fail_inner_cleanup', False):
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
            if fail == "cleanup" or getattr(self, 'fail_inner_cleanup', False):
                raise RuntimeError("forward cleanup")

        def verify(_deployment, vm_ids):
            self.events.append("sshd")
            return {vm_id: object() for vm_id in vm_ids}

        @contextmanager
        def transport_scope():
            yield object()
            self.events.append('close regctl')
            raise RuntimeError('transport cleanup')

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
                raise getattr(self, 'phase_failure', RuntimeError('software'))
            if phase_only and getattr(self, 'fresh_native', False):
                return actual_software(*_args, **_kwargs)
            return None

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
            if fail == "state sync" and args[-1].phase_completed == (
                self.experiment.run.targets[-1]
            ):
                raise ReceiptDurabilityError("state replaced but directory sync failed")
            return path

        with ExitStack() as stack:
            prefix = "modules.pilot_execution."
            effects = {
                "resolve_experiment": Mock(return_value=self.experiment),
                "prepare_invocation": self.admitted,
                "python_bootstrap.bootstrap_guest": self.bootstrap_python,
                "qemu_runtime.prepare": Mock(return_value=self.launch),
                "qemu_runtime.deploy": deploy,
                "RegctlTransport": Mock(return_value=transport_scope()
                    if getattr(self, 'fail_transport_cleanup', False) else ExitStack()),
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
                if fail == "base preflight" else _base_recipes if phase_only
                else Mock(return_value=self.recipes()),
                "AnsibleRunner": Mock(),
                "write_state": save,
            }
            def selected_lock(experiment):
                self.selected_prepared = prepare_lock(experiment)
                return self.selected_prepared
            effects['prepare_lock'] = Mock(side_effect=selected_lock)
            self.effects = effects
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
                stack.enter_context(patch(
                    "modules.infrastructure.qemu.sshd_admission.attest_sshd", side_effect=verify,
                ))
                return continuum.cli([str(source)])
            return run_pilot(
                source or Path("experiment.yaml"),
                repo_root=Path(__file__).resolve().parents[2],
                attest_sshd=verify, **callbacks,
            )

    def benchmark_continuation(self, *, ordinary=False, delete=True, producer="fresh", fail=None,
                               cli=False, produce_entries=False, network=False,
                               expected_state_sha256=None, endpoint_count=None):
        """Actual normal entry, admission/dispatch/state/attempt/result; only transports are fake."""
        import base64
        import pwd
        from input.configuration.resolved_lock import _intent
        from input.configuration.resolve_experiment import resolve_experiment
        from modules.infrastructure.qemu import phase_attempt
        if ordinary:
            self.ordinary_endpoint("example.org/finite@sha256:" + "4" * 64)
        if network:
            self.experiment = replace(self.experiment,
                provider=replace(self.experiment.provider,
                                 config={**self.experiment.provider.config, "netperf": True}),
                infrastructure=replace(self.experiment.infrastructure, network=replace(
                    self.experiment.infrastructure.network, emulation=True)))
        settings = json.loads(prepare_lock(self.experiment).serialized)["payload"]["settings"]
        document, environment, software = _intent(settings)
        if endpoint_count is not None:
            endpoint, = (cluster for cluster in document['infrastructure']['clusters']
                         if cluster['tier'] == 'endpoint')
            endpoint['resources']['vms']['count'] = endpoint_count
        inputs = self.root / "inputs"
        inputs.mkdir()
        software.update(kind="ContinuumSoftware", schema_version=1)
        profile = inputs / "software.yaml"
        profile.write_text(yaml.safe_dump(software))
        environment.update(kind="ContinuumEnvironment", schema_version=1)
        if cli:
            tools = self.tools("regctl", "guest_python_bundle", "guest_python_manifest")
            if not ordinary:
                tools["flannel_manifest"] = str(self.manifest)
            environment["provider"]["config"]["tools"] = tools
        environment["provider"]["config"]["delete_on_exit"] = False
        prior_env = inputs / "prior-environment.yaml"
        prior_env.write_text(yaml.safe_dump(environment))
        document.update(kind="ContinuumExperiment", schema_version=1,
                        use={"environment": str(prior_env), "software": str(profile)})
        benchmark = document.pop("benchmark")
        document["run"].update(targets=["infrastructure", "software"], prepare_for_resume=False)
        prior_source = inputs / "prior.yaml"
        prior_source.write_text(yaml.safe_dump(document))
        prior = resolve_experiment(prior_source)
        prepared = prepare_lock(prior)
        document["benchmark"] = benchmark
        document["run"]["targets"] = ["benchmark"]
        environment["provider"]["config"]["delete_on_exit"] = delete
        current_env = inputs / "environment.yaml"
        current_env.write_text(yaml.safe_dump(environment))
        document["use"]["environment"] = str(current_env)
        source = inputs / "benchmark.yaml"
        source.write_text(yaml.safe_dump(document))
        current = resolve_experiment(source)
        capacities = (HostCapacity("local", tuple(range(64))),)
        owner = pwd.getpwuid(os.geteuid()).pw_name
        launch = qemu_runtime._plan_guests(current, capacities, Path(__file__).resolve().parents[2], owner)
        self.normal_base_ips = launch.owner.base_ips
        domains = tuple(qemu_runtime.qemu._bound_domain(launch.config, launch.owner,
                        str(UUID(int=index)), guest.name)
                        for index, guest in enumerate(launch.guests, 1))
        deployment = qemu_runtime._deployment(launch, domains)
        root = self.base / ".continuum"
        root.mkdir(mode=0o700)
        directory = self.evidence / UUID(int=100).hex
        directory.mkdir(mode=0o700)
        state = pilot_execution.record_infrastructure(prior, prepared, deployment.owners,
            deployment.allocations, str(UUID(int=100)), deployment.bindings,
            pilot_execution.datetime.now(pilot_execution.timezone.utc))
        attempt = None
        if producer == "fresh":
            write_state(prior, prepared, deployment.owners, deployment.allocations, state)
        if producer == "retained":
            infra = replace(prior, run=replace(prior.run, targets=("infrastructure",),
                                              prepare_for_resume=True))
            infra_lock = prepare_lock(infra)
            write_private_receipt(root / "experiment_lock.json", infra_lock.serialized, "lock")
            write_state(infra, infra_lock, deployment.owners, deployment.allocations, state)
            prior = replace(prior, run=replace(prior.run, targets=("software",),
                                               required_prior_phase="infrastructure"))
            prepared = prepare_lock(prior)
            attempt = phase_attempt.begin_attempt(
                prior, prepared, state, directory, predecessor_lock=infra_lock.serialized,
            )
        state = pilot_execution.advance_state(state, prior, prepared, deployment.owners,
            deployment.allocations, "software", pilot_execution.datetime.now(pilot_execution.timezone.utc))
        write_state(prior, prepared, deployment.owners, deployment.allocations, state)
        write_private_receipt(root / "experiment_lock.json", prepared.serialized, "lock")
        write_private_receipt(directory / "experiment_lock.json", prepared.serialized, "lock")
        completion = pilot_execution.PhaseLegCompletion(
            str(UUID(int=100)), directory, prepared, "software",
            "intentionally-retained", "verified", None, (), ())
        leg = {**pilot_execution._leg_receipt(completion), "kind": "ContinuumPhaseLeg"}
        if producer == "fresh":
            raw = (root / "state.json").read_bytes()
            write_private_receipt(directory / "deployment_state.json", raw, "snapshot")
            leg.update(requested_targets=["infrastructure", "software"],
                       deployment_teardown={"requested": False, "status": "not_requested"},
                       deployment_state={"path": "deployment_state.json", "size": len(raw),
                                         "sha256": "sha256:" + hashlib.sha256(raw).hexdigest()})
            if network:
                baseline = canonical_json({"schema_version": 1, "status": "complete",
                                           "synthetic_network_fixture": True}) + b"\n"
                write_private_receipt(directory / "network_validation.json", baseline, "network")
                write_private_receipt(root / "network_validation.json", baseline, "network")
                leg["network_validation"] = {"path": "network_validation.json",
                    "size": len(baseline), "sha256": "sha256:" + hashlib.sha256(baseline).hexdigest()}
                if fail == "network hash":
                    leg["network_validation"]["sha256"] = "sha256:" + "0" * 64
                if fail == "network workspace":
                    write_private_receipt(root / "network_validation.json", b"{}\n", "drift")
            filename = "phase_leg.json"
        else:
            phase_attempt.complete_attempt(attempt, prepared, state)
            write_private_receipt(directory / 'deployment_state.json',
                                  (root / 'state.json').read_bytes(), 'state snapshot')
            leg.update(kind="ContinuumRetainedLeg", same_source_revision="operator-precondition",
                       deployment_state=pilot_execution._state_snapshot_pin(directory))
            filename = "retained_leg.json"
        write_private_receipt(directory / filename, canonical_json(leg) + b"\n", "leg")
        deployment.ssh_key.parent.mkdir(mode=0o700)
        write_private_receipt(deployment.ssh_key, b"fixture; never executed", "key")
        pins = b"".join((guest.ip + " ssh-ed25519 " + base64.b64encode(
            b"\0\0\0\x0bssh-ed25519\0\0\0 " + bytes([index]) * 32).decode() + "\n").encode()
            for index, guest in enumerate(deployment.bindings, 1))
        write_private_receipt(deployment.known_hosts, pins, "pins")
        self.workload_ips = tuple(sorted(guest.ip for guest in deployment.bindings))
        self.admission = replace(self.admission, reserved_ips=self.workload_ips)
        if fail == "missing evidence":
            (directory / filename).unlink()
        if fail == "existing attempt":
            write_private_receipt(root / "benchmark_attempt.json", b"{}\n", "fixture marker")
        if fail == "duplicate evidence":
            copied = self.evidence / UUID(int=300).hex
            shutil.copytree(directory, copied)
            duplicate = json.loads((copied / filename).read_bytes())
            duplicate["run_id"] = str(UUID(int=300))
            write_private_receipt(copied / filename, canonical_json(duplicate) + b"\n", "copy")
        original_state = (root / "state.json").read_bytes()
        events = []
        running_benchmark = True
        @contextmanager
        def guard():
            events.append("guard")
            yield
            events.append("unguard")
        @contextmanager
        def resource(name, value):
            events.append(name)
            yield value
            events.append("close " + name)
            if fail == name + " cleanup":
                raise RuntimeError(name + " cleanup")
        def metadata(_transport, item):
            events.append("origin")
            return ImageIdentity(LeafManifest(item.source_manifest_digest,
                BlobDescriptor(item.expected_config_digest, 1, "config"), ()), item.platform)
        def stage(batch, registry, *_args, **_kwargs):
            events.append("stage")
            benchmark_phase, = (phase for phase in prepare_lock(current).plan.phases
                                if phase.phase == "benchmark")
            self.assertEqual({(row.owner, row.role) for row in batch.declarations},
                {(row.owner, row.role) for row in (*software_phase.images,
                    *(benchmark_phase.images if running_benchmark else ()))})
            return tuple(StagedImage(item.local_name,
                f"{registry.guest_authority}/{item.local_name.partition(':')[0]}@{item.source_manifest_digest}",
                batch.sources[(item.source_ref, item.platform, item.expected_config_digest)],
                ((item.owner, item.role),)) for item in batch.declarations)
        def forwards(registry, declarations, staged, targets, **_kwargs):
            _assigned_images(registry, declarations, staged)
            self.assertEqual(set(targets), {vm for item in declarations for vm in item.target_vm_ids})
            return resource("forwards", RegistryForwards(registry, tuple(targets.values()),
                             tuple(Mock(spec=["assert_live"]) for _ in targets)))
        software_phase, = (p for p in prepare_lock(current).plan.phases if p.phase == "software")
        images = {i.role: (f"127.0.0.1:5000/{i.local_name}",
                  f"127.0.0.1:5000/{i.local_name.partition(':')[0]}@{i.source_manifest_digest}",
                  i.expected_config_digest) for i in software_phase.images}
        clouds = [g for g in deployment.bindings if g.name.startswith("cloud")]

        def pods():
            return kubernetes_pods(clouds, images)

        def query(context, guest, args, **_kwargs):
            events.append("query")
            self.assertFalse((root / "benchmark_attempt.json").exists())
            self.assertNotIn("pull", args)
            if args[0] == "kubectl":
                self.assertIn(f"--kubeconfig=/home/{clouds[0].name}/.kube/config", args)
            if args[:3] == ("sudo", "-n", "crictl"):
                self.assertIn("--runtime-endpoint=unix:///run/containerd/containerd.sock", args)
                self.assertIn("--image-endpoint=unix:///run/containerd/containerd.sock", args)
            if fail == "software identity":
                raise ValueError("software identity")
            if args[0] == "systemctl":
                value = "active" if args[1] == "is-active" else "enabled"
                if fail == "service":
                    value = "inactive"
            elif args[0] == "dpkg-query":
                value = "1.6.9-1"
            elif args[0] == "/usr/bin/python3":
                value = json.dumps({"ID": "fixture-daemon", "OSType": "linux",
                                    "Architecture": "x86_64", "Name": guest.name.replace("_", "")})
            elif "view" in args:
                value = "https://" + ("192.0.2.99" if fail == "config" else clouds[0].ip) + ":6443"
            elif "version" in args:
                value = json.dumps({key: {"gitVersion": "v1.27.1" if fail == "version" else "v1.27.0"}
                                    for key in ("clientVersion", "serverVersion")})
            elif "nodes" in args:
                rows = [node(g.name.replace("_", ""), g.ip) for g in clouds]
                for row in rows:
                    row["status"]["nodeInfo"] = {"kubeletVersion": "v1.27.0"}
                events.append("nodes")
                if fail == "kubelet" and events.count("nodes") == 1:
                    rows[0]["status"]["nodeInfo"]["kubeletVersion"] = "v1.27.1"
                value = json.dumps({"items": rows})
            elif "inspecti" in args:
                image = next(i for i in images.values() if args[-1] in i[:2])
                value = json.dumps({"status": {"id": "wrong" if fail == "image" else image[2],
                                                "repoDigests": [image[1]]}})
            elif "crictl" in args and "info" in args:
                value = json.dumps({"config": {"sandboxImage": images["pause"][1], "registry": {
                    "mirrors": {"127.0.0.1:5000": {"endpoint": ["http://127.0.0.1:5000"]}}}}})
            elif "inspectp" in args:
                value = json.dumps({"status": {"id": args[-1]},
                                    "info": {"image": images["pause"][0]}})
            elif "crictl" in args:
                value = json.dumps({"items": [{"id": f"{index+1:064x}", "metadata": p["metadata"], "state": "SANDBOX_READY"}
                    for index, p in enumerate(pods()) if p["spec"]["nodeName"] == guest.name.replace("_", "")
                    and ("--namespace" not in args or re.fullmatch(
                        args[args.index("--namespace") + 1], p["metadata"]["namespace"]))]})
            else:
                value = json.dumps({"items": [p for p in pods() if "-n" not in args
                    or p["metadata"]["namespace"] == args[args.index("-n") + 1]]})
            path = context.evidence_root / f"query-{len(list(context.evidence_root.iterdir()))}.json"
            write_private_receipt(path, canonical_json({"synthetic_argv": list(args), "stdout": value}), "query")
            if fail == "lock drift":
                write_private_receipt(root / "experiment_lock.json", b"{}\n", "drift fixture")
            return value.splitlines()
        def virsh(_config, _owner, *args):
            if args[0] == "list":
                return [d.uuid for d in domains]
            d = next(d for d in domains if d.uuid == args[-1])
            return [f'<domain><name>{d.name}</name><uuid>{d.uuid}</uuid><devices>'
                f'<disk type="file" device="disk"><source file="{d.disks[0]}"/><target dev="vda"/></disk>'
                f'<disk type="file" device="disk"><source file="{d.disks[1]}"/><target dev="vdb"/></disk></devices></domain>']
        def attest(*_args):
            if running_benchmark:
                self.assertTrue((root / "benchmark_attempt.json").exists())
            events.append("sshd")
            return {}
        def execute(exp, plan, _dep, _runner, staged, _forwards, invocation):
            events.append("benchmark")
            self.assertIs(exp, plan_experiment[0])
            if fail == "benchmark":
                self.expected_primary = KeyboardInterrupt("benchmark")
                raise self.expected_primary
            artifact = invocation / "fixture.stdout"
            artifact.write_bytes(b"synthetic functional evidence, not a physical result")
            if fail == "network result missing":
                (invocation / "retained_network_validation.json").unlink()
            if fail == "network predecessor missing":
                (invocation / "retained/software_network_validation.json").unlink()
            benchmark_phase, = (phase for phase in plan.phases if phase.phase == "benchmark")
            expected = {(row.owner, row.role) for row in benchmark_phase.images}
            image = next(image for image in staged if set(image.bindings) & expected)
            declaration, = (d for d in plan.image_declarations if (d.owner, d.role) == image.bindings[0])
            guest = next(g for g in deployment.bindings if g.vm_id == declaration.target_vm_ids[0])
            evidence = BenchmarkExecution(exp.benchmark.descriptor.name, {}, ("fixture.stdout",),
                {"fixture.stdout": "fixture.stdout"}, ({"role": declaration.role, "vm_id": guest.vm_id,
                 "source_ref": declaration.source_ref, "staged_ref": image.immutable_ref,
                 "manifest_digest": image.identity.manifest_digest, "config_digest": image.identity.config_digest,
                 "observed_image_id": image.identity.config_digest},), ({"role": declaration.role,
                 "vm_id": guest.vm_id, "guest_name": guest.name, "runtime_node": guest.name.replace("_", "")},),
                {"planned": 1, "completed": 1}, {"elapsed": 1.0}, "succeeded", None, "succeeded", None)
            if fail == "missing data":
                from modules.benchmarks.execution import BenchmarkFailure
                raise BenchmarkFailure(replace(evidence, status="missing_required_data"))
            if fail == "returned failure":
                return replace(evidence, status="missing_required_data")
            return evidence
        module = __import__("importlib").import_module(f"modules.benchmarks.{current.benchmark.descriptor.name}.runtime")
        plan_experiment = []
        original_load = load_benchmark_runtime
        def load(prepared, **kwargs):
            plan_experiment.append(prepared.experiment)
            return original_load(prepared, **kwargs)
        def identity(*_args, **_kwargs):
            events.append("identity")
            if fail == "identity" and events.count("identity") > 1:
                raise RuntimeError("final identity")
        def destroy(*_args):
            events.append("destroy")
            if fail == "teardown":
                raise RuntimeError("owned teardown")
        actual_write_state = pilot_execution.write_state
        def publish(*args):
            result = actual_write_state(*args)
            if fail == "state sync" and args[-1].phase_completed == "benchmark":
                raise ReceiptDurabilityError("state replaced; sync uncertain")
            return result
        def network_verify(_launch, actual, raw, output):
            events.append("network")
            self.assertEqual(actual.bindings, deployment.bindings)
            self.assertEqual(raw, baseline)
            self.assertFalse((root / "benchmark_attempt.json").exists())
            write_private_receipt(output, canonical_json({"schema_version": 1,
                "status": "complete", "synthetic_network_fixture": True}) + b"\n", "network")
            return output
        self.continuation = (events, root, original_state, directory)
        def invoke_cli(path, phase):
            output = io.StringIO()
            with redirect_stdout(output):
                status = continuum.cli([str(path)])
            if status:
                self.assertEqual(output.getvalue(), "")
                return status
            printed, = output.getvalue().splitlines()
            receipt = Path(printed)
            self.assertTrue(receipt.is_file())
            self.assertEqual(receipt.parent.parent, self.evidence)
            self.assertNotIn(receipt.parent, self.cli_paths.values())
            self.assertNotIn(phase, self.cli_paths)
            self.cli_paths[phase] = receipt.parent
            resolved = resolve_experiment(path)
            observed = json.loads((receipt.parent / "invocation.json").read_bytes())
            expected = set(self.workload_ips)
            if resolved.run.required_prior_phase is None:
                expected.update(self.normal_base_ips)
            self.assertEqual(observed["reserved_ips"], sorted(expected))
            self.assertEqual((receipt.parent / 'experiment_lock.json').read_bytes(),
                             prepare_lock(resolved).serialized)
            if phase == "benchmark":
                self.assertEqual(receipt.name, "result.json")
            else:
                fresh = resolved.run.targets == ("infrastructure", "software")
                self.assertEqual(receipt.name, "phase_leg.json" if fresh else "retained_leg.json")
                self.assertEqual(json.loads(receipt.read_bytes())["phase_completed"], phase)
            return status

        def produce(path, phase):
            if cli:
                self.assertEqual(invoke_cli(path, phase), 0)
                return self.cli_paths[phase]
            completion = run_pilot(
                path, output_dir=self.evidence, repo_root=Path(__file__).resolve().parents[2],
                attest_sshd=attest,
            )
            self.assertEqual(completion.phase_completed, phase)
            return completion.directory

        with ExitStack() as stack:
            if cli:
                from modules.infrastructure.qemu import host_transport
                stack.enter_context(patch.object(host_transport, 'observe', return_value={
                    'uid': os.geteuid(), 'machine_id': self.admission.machine_id, 'login': owner,
                    'root': str(self.base), 'real_root': str(self.base),
                    'libvirt_uid': self.admission.libvirt_uid}))
            else:
                stack.enter_context(patch.object(pilot_execution, 'prepare_invocation',
                                                 self.admitted))
            for target, effect in {
                "modules.runtime_dispatch.load_benchmark_runtime": load,
                "modules.pilot_execution.RegctlTransport": lambda _path: resource("regctl", object()),
                "infrastructure.pinned_image_registry._source_identity": metadata,
                "modules.pilot_execution.preflight_owned_registry": Mock(),
                "modules.pilot_execution._read_flannel": lambda _path: _flannel_fixture(),
                "modules.pilot_execution.owned_registry": lambda *_args: resource("registry", self.registry),
                "modules.pilot_execution.stage_pinned_images": stage,
                "modules.pilot_execution.registry_forwards": forwards,
                "modules.software.phase_execution.retained_query": query,
                "modules.infrastructure.qemu.runtime.admit_hosts": Mock(return_value=capacities),
                "modules.infrastructure.qemu.runtime._inspect_workspace_root": Mock(),
                "modules.infrastructure.qemu.runtime.account_guard": guard,
                "infrastructure.qemu.qemu._system_virsh": virsh,
                "modules.infrastructure.qemu.runtime._verify_guest_ssh": identity,
                "infrastructure.qemu.qemu.destroy_bound_domains": destroy,
                "infrastructure.qemu.qemu.scrub_unattached_seeds": Mock(),
                "subprocess.Popen": Mock(side_effect=AssertionError("no real process sink")),
                "modules.infrastructure.qemu.sshd_admission.attest_sshd": attest,
                "modules.pilot_execution.write_state": publish,
                "modules.pilot_execution.verify_retained_links": network_verify,
            }.items():
                stack.enter_context(patch(target, effect))
            from modules.software.kubernetes import runtime_assets
            stack.enter_context(patch.object(runtime_assets, "render_flannel",
                                             return_value="offline pinned-source fixture"))
            if produce_entries:
                # Produce the predecessor through normal entries and real state/receipt writers.
                # Only QEMU effects and the already tested SOFTWARE installation are inert sinks.
                running_benchmark = False
                shutil.rmtree(directory)
                shutil.rmtree(root)
                prior_document = yaml.safe_load(prior_source.read_bytes())
                if producer == "retained":
                    prior_document["run"].update(
                        targets=["infrastructure"], prepare_for_resume=True,
                    )
                producer_source = inputs / "actual-producer.yaml"
                producer_source.write_text(yaml.safe_dump(prior_document))
                producer_experiment = resolve_experiment(producer_source)
                producer_launch = qemu_runtime.plan(
                    producer_experiment, capacities, repo_root=Path(__file__).resolve().parents[2],
                    username=owner,
                    base_recipes=_base_recipes(
                        producer_experiment, prepare_lock(producer_experiment),
                        repo_root=Path(__file__).resolve().parents[2]),
                )

                @contextmanager
                def inert_deploy(*_args, **_kwargs):
                    root.mkdir(mode=0o700)
                    deployment.ssh_key.parent.mkdir(mode=0o700)
                    write_private_receipt(deployment.ssh_key, b"fixture; never executed", "key")
                    write_private_receipt(deployment.known_hosts, pins, "pins")
                    yield deployment

                self.admission = replace(
                    self.admission, reserved_ips=tuple(sorted(producer_launch.addresses)),
                )
                with patch.object(qemu_runtime, "prepare", return_value=producer_launch), \
                        patch.object(qemu_runtime, "deploy", side_effect=inert_deploy), \
                        patch.object(pilot_execution, "execute_software", Mock()):
                    directory = produce(
                        producer_source, "infrastructure" if producer == "retained" else "software",
                    )
                    self.admission = replace(self.admission, reserved_ips=self.workload_ips)
                    if producer == "retained":
                        prior_document["run"].update(targets=["software"], prepare_for_resume=False)
                        consumer_source = inputs / "actual-software.yaml"
                        consumer_source.write_text(yaml.safe_dump(prior_document))
                        directory = produce(consumer_source, "software")
                original_state = (root / "state.json").read_bytes()
                events.clear()
                running_benchmark = True
            if cli:
                # The real CLI uses the installed run callback; only its workload transport is replaced.
                from modules.runtime_dispatch import BenchmarkRuntime
                def installed(prepared, **kwargs):
                    runtime = load(prepared, **kwargs)
                    return BenchmarkRuntime(runtime.procedure_id, runtime.preflight, execute,
                                            runtime.finalize_result)
                stack.enter_context(patch("modules.runtime_dispatch.load_benchmark_runtime", installed))
                result = invoke_cli(source, "benchmark")
            else:
                result = run_pilot(source, output_dir=self.evidence,
                    repo_root=Path(__file__).resolve().parents[2],
                    attest_sshd=attest, run_benchmark=execute,
                    finalize_result=module.finalize_result,
                    benchmark_success_type=BenchmarkExecution,
                    **({'expected_state_sha256': expected_state_sha256,
                        'run_id': 'a0000000000040008000000000000001',
                        'expected_lock_sha256': 'sha256:'+hashlib.sha256(
                            prepare_lock(current).serialized).hexdigest()}
                       if expected_state_sha256 is not None else {}))
        self.continuation = (events, root, original_state, directory)
        self.assertEqual(len(plan_experiment), 1)
        return result
