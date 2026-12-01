"""Offline checks for the staged canonical local pilot coordinator."""

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, replace
import hashlib
import json
import os
import re
import shlex
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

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
    run_pilot as _run_pilot,
)
from modules import pilot_execution
from modules.benchmarks.execution import BenchmarkExecution
from input.configuration.resolved_lock import prepare_lock
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.descriptor_discovery import ModuleKind
from tests.unit import test_owned_plan
from tests.unit import test_ordinary_workload
from modules.runtime_dispatch import load_benchmark_runtime
from tests.unit.test_scoped_software import flannel_fixture as _flannel_fixture
from infrastructure.pinned_image_registry import PreparedImageBatch, StagedImage
from infrastructure.registry_forwarding import RegistryForwards, _assigned_images
from input.configuration.runtime_receipt import canonical_json, write_private_receipt


@dataclass(frozen=True)
class SuccessfulBenchmark:
    """Fixture result returned only after benchmark success."""

    metric: str


def run_pilot(source, admission_path, **kwargs):
    # Historical receipt fixtures feed typed inputs to the ordinary coordinator.
    if isinstance(admission_path, (str, Path)):
        admission_path = pilot_execution.load_admission(admission_path, retained=True)
    return _run_pilot(source, admission_path, **kwargs)


class PilotExecutionTests(unittest.TestCase):
    def test_ordinary_three_legs_derive_reservations_without_receipt_or_config_rewrite(self):
        result = self.benchmark_continuation(producer='retained',
                                             produce_entries=True, normal_inputs=True)
        self.assertTrue(result.is_file())
        self.assertEqual(self.normal_reservations[0], self.normal_reservations[1] |
                         frozenset(self.normal_base_ips))
        self.assertEqual(self.normal_reservations[1], self.normal_reservations[2])
        self.assertEqual(len(self.normal_reservations), 3)

    def test_ordinary_three_legs_support_the_single_endpoint_smoke_topology(self):
        result = self.benchmark_continuation(producer='retained', produce_entries=True,
                                             normal_inputs=True, endpoint_count=1)
        self.assertTrue(result.is_file())
        self.assertEqual(len(self.normal_reservations[1]), 3)
        self.assertEqual(self.normal_reservations[1], self.normal_reservations[2])

    def test_runner_handoff_binds_source_and_nonce_before_any_phase_dispatch(self):
        """Reject mismatched source or reused nonce before coordinator dispatch."""
        source = self.fresh_case(software=False, delete=True)
        prepared = prepare_lock(pilot_execution.resolve_experiment(source))
        expected = 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()
        nonce = 'a0000000000040008000000000000001'
        with patch.object(pilot_execution, 'prepare_invocation',
                          return_value=SimpleNamespace(evidence_root=self.evidence)) as admission, \
                patch.object(pilot_execution, '_run_fresh_phase_experiment',
                             return_value='bound') as dispatch:
            self.assertEqual(run_pilot(source, None,
                repo_root=Path(__file__).resolve().parents[2],
                attest_sshd=lambda **_kwargs: None, run_id=nonce,
                expected_lock_sha256=expected), 'bound')
            self.assertEqual(dispatch.call_args.kwargs['run_id'], UUID(hex=nonce))
            admission.reset_mock()
            dispatch.reset_mock()
            with self.assertRaisesRegex(ValueError, 'lock'):
                run_pilot(source, None, repo_root=Path(__file__).resolve().parents[2],
                    attest_sshd=lambda **_kwargs: None, run_id=nonce,
                    expected_lock_sha256='sha256:'+'f'*64)
            admission.assert_not_called()
            dispatch.assert_not_called()
            (self.evidence/nonce).mkdir()
            with self.assertRaisesRegex(ValueError, 'already exists'):
                run_pilot(source, None, repo_root=Path(__file__).resolve().parents[2],
                    attest_sshd=lambda **_kwargs: None, run_id=nonce,
                    expected_lock_sha256=expected)
            dispatch.assert_not_called()

    def benchmark_continuation(self, *, ordinary=False, delete=True, producer="fresh", fail=None,
                               cli=False, produce_entries=False, network=False,
                               expected_state_sha256=None, normal_inputs=False,
                               endpoint_count=None):
        """Actual normal entry, admission/dispatch/state/attempt/result; only transports are fake."""
        import base64
        import pwd
        import shutil
        from input.configuration.resolved_lock import _intent
        from input.configuration.resolve_experiment import resolve_experiment
        from modules.infrastructure.qemu import phase_attempt
        from tests.unit.test_scoped_software import pod, node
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
        if normal_inputs:
            environment['provider']['config']['tools'] = {key: self.raw[key] for key in (
                'regctl', 'guest_python_bundle', 'guest_python_manifest', 'flannel_manifest')}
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
        self.normal_reservations = []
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
            attempt = phase_attempt.begin_attempt(prior, prepared, state, directory)
        state = pilot_execution.advance_state(state, prior, prepared, deployment.owners,
            deployment.allocations, "software", pilot_execution.datetime.now(pilot_execution.timezone.utc))
        write_state(prior, prepared, deployment.owners, deployment.allocations, state)
        write_private_receipt(root / "experiment_lock.json", prepared.serialized, "lock")
        write_private_receipt(directory / "experiment_lock.json", prepared.serialized, "lock")
        completion = pilot_execution.PhaseLegCompletion(str(UUID(int=100)), directory,
            "sha256:" + hashlib.sha256(prepared.serialized).hexdigest(), "software",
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
        self.raw["reserved_ips"] = sorted(guest.ip for guest in deployment.bindings)
        if ordinary:
            self.raw.pop("flannel_manifest", None)
        self.write_admission()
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
        def metadata(declarations, _transport, *, mode):
            declarations = tuple(declarations)
            return PreparedImageBatch(declarations, mode, {
                (item.source_ref, item.platform, item.expected_config_digest): ImageIdentity(
                    LeafManifest(item.source_manifest_digest,
                        BlobDescriptor(item.expected_config_digest, 1, "config"), ()), item.platform)
                for item in declarations})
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
            result = []
            from modules.software.kubernetes.runtime_assets import KUBE_IMAGE_SLOTS, FLANNEL_CONTAINERS
            for index, guest in enumerate(clouds):
                name = guest.name.replace("_", "")
                for role in ("kube-proxy", "coredns", *(slot[0] for slot in KUBE_IMAGE_SLOTS if slot[3] and index == 0)):
                    result.append(pod(name, "kube-system", role + "-" + name,
                                      {"containers": {role: role}}, images))
                result.append(pod(name, "kube-flannel", "kube-flannel-ds-" + name,
                                  FLANNEL_CONTAINERS, images, immutable=True))
            return result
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
        with ExitStack() as stack:
            if normal_inputs:
                from modules.infrastructure.qemu import host_transport
                stack.enter_context(patch.object(host_transport, 'observe', return_value={
                    'uid': os.geteuid(), 'machine_id': self.raw['machine_id'], 'login': owner,
                    'root': str(self.base), 'real_root': str(self.base),
                    'libvirt_uid': self.raw['libvirt_uid']}))
                stack.enter_context(patch.object(pilot_execution, 'load_admission',
                    side_effect=AssertionError('ordinary route must not load admission files')))
                original_prepare = pilot_execution.prepare_invocation
                def prepare(*args, **kwargs):
                    result = original_prepare(*args, **kwargs)
                    self.normal_reservations.append(frozenset(result.reserved_ips))
                    return result
                stack.enter_context(patch.object(pilot_execution, 'prepare_invocation', prepare))
            entry = pilot_execution.run_pilot if normal_inputs else run_pilot
            entry_input = None if normal_inputs else self.path
            for target, effect in {
                "modules.runtime_dispatch.load_benchmark_runtime": load,
                "modules.pilot_execution.RegctlTransport": lambda _path: resource("regctl", object()),
                "modules.pilot_execution.preflight_pinned_images": metadata,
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
                    prior_document["run"].update(targets=["infrastructure"], prepare_for_resume=True)
                producer_source = inputs / "actual-producer.yaml"
                producer_source.write_text(yaml.safe_dump(prior_document))
                producer_experiment = resolve_experiment(producer_source)
                producer_launch = qemu_runtime.plan(
                    producer_experiment, capacities, repo_root=Path(__file__).resolve().parents[2],
                    username=owner,
                    base_recipes=pilot_execution._base_recipes(producer_experiment,
                        prepare_lock(producer_experiment), load_admission(self.path),
                        repo_root=Path(__file__).resolve().parents[2]),
                )

                @contextmanager
                def inert_deploy(*_args, **_kwargs):
                    root.mkdir(mode=0o700)
                    deployment.ssh_key.parent.mkdir(mode=0o700)
                    write_private_receipt(deployment.ssh_key, b"fixture; never executed", "key")
                    write_private_receipt(deployment.known_hosts, pins, "pins")
                    yield deployment

                self.raw["reserved_ips"] = sorted(producer_launch.addresses)
                self.write_admission()
                with patch.object(qemu_runtime, "prepare", return_value=producer_launch), \
                        patch.object(qemu_runtime, "deploy", side_effect=inert_deploy), \
                        patch.object(pilot_execution, "execute_software", Mock()):
                    predecessor = entry(producer_source, entry_input, output_dir=self.evidence,
                        repo_root=Path(__file__).resolve().parents[2], attest_sshd=attest)
                    self.assertEqual(predecessor.phase_completed,
                                     "infrastructure" if producer == "retained" else "software")
                    self.raw["reserved_ips"] = sorted(g.ip for g in deployment.bindings)
                    self.write_admission()
                    if producer == "retained":
                        prior_document["run"].update(targets=["software"], prepare_for_resume=False)
                        consumer_source = inputs / "actual-software.yaml"
                        consumer_source.write_text(yaml.safe_dump(prior_document))
                        predecessor = entry(consumer_source, entry_input, output_dir=self.evidence,
                            repo_root=Path(__file__).resolve().parents[2], attest_sshd=attest)
                        self.assertEqual(predecessor.phase_completed, "software")
                directory = predecessor.directory
                original_state = (root / "state.json").read_bytes()
                events.clear()
                running_benchmark = True
            if cli:
                import continuum
                stack.enter_context(patch("modules.pilot_execution._run_retained_benchmark",
                    wraps=pilot_execution._run_retained_benchmark))
                # The real CLI uses the installed run callback; only its workload transport is replaced.
                from modules.runtime_dispatch import BenchmarkRuntime
                def installed(prepared, **kwargs):
                    runtime = load(prepared, **kwargs)
                    return BenchmarkRuntime(runtime.procedure_id, runtime.preflight, execute,
                                            runtime.finalize_result)
                stack.enter_context(patch("modules.runtime_dispatch.load_benchmark_runtime", installed))
                stack.enter_context(patch.object(pilot_execution, 'prepare_invocation',
                    side_effect=lambda *_args, **_kwargs: load_admission(self.path, retained=True)))
                result = continuum.cli([str(source)])
            else:
                result = entry(source, entry_input, output_dir=self.evidence,
                    repo_root=Path(__file__).resolve().parents[2],
                    attest_sshd=attest, run_benchmark=execute, finalize_result=module.finalize_result,
                    benchmark_success_type=BenchmarkExecution,
                    **({'expected_state_sha256': expected_state_sha256,
                        'run_id': 'a0000000000040008000000000000001',
                        'expected_lock_sha256': 'sha256:'+hashlib.sha256(
                            prepare_lock(current).serialized).hexdigest()}
                       if expected_state_sha256 is not None else {}))
        self.continuation = (events, root, original_state, directory)
        self.assertEqual(len(plan_experiment), 1)
        return result

    def test_runner_predecessor_mismatch_fails_inside_guard_before_resumed_effects(self):
        with patch.object(pilot_execution, '_admit_prior_software') as prior, \
                self.assertRaisesRegex(ValueError, 'predecessor state differs'):
            self.benchmark_continuation(expected_state_sha256='sha256:'+'f'*64)
        prior.assert_not_called()
        self.assertFalse((self.base / '.continuum/benchmark_attempt.json').exists())

    def test_shaped_benchmark_authenticates_seed_then_verifies_network_before_guest_effects(self):
        """Real coordination retains current and prior network proofs in the portable bundle."""
        from modules.benchmarks.result_bundle import load_result_bundle
        path = self.benchmark_continuation(network=True)
        result = load_result_bundle(path.parent)
        self.assertTrue(result["acceptance"]["passed"])
        self.assertIn("retained.network_validation", result["artifacts"])
        events, root, _, _ = self.continuation
        self.assertLess(events.index("network"), events.index("query"))
        self.assertLess(events.index("network"), events.index("sshd"))
        self.assertTrue((root / "benchmark_attempt_completed.json").exists())

    def test_shaped_benchmark_rejects_unbound_seed_bytes_before_probes_or_phase_attempt(self):
        """A corrupt hash or workspace substitution cannot authorize any guest workload."""
        for failure in ("network hash", "network workspace"):
            fixture = PilotExecutionTests()
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                fixture.benchmark_continuation(network=True, fail=failure)
            events, root, original, _ = fixture.continuation
            self.assertNotIn("network", events)
            self.assertNotIn("sshd", events)
            self.assertNotIn("benchmark", events)
            self.assertNotIn("destroy", events)
            self.assertEqual((root / "state.json").read_bytes(), original)
            self.assertFalse((root / "benchmark_attempt.json").exists())

    def test_missing_retained_network_proof_cannot_complete_the_phase(self):
        """Successful workload counts cannot hide deletion of required current network evidence."""
        from modules.benchmarks.result_bundle import load_result_bundle
        for failure, role in (("network result missing", "retained.network_validation"),
                              ("network predecessor missing",
                               "retained.retained.software_network_validation.json")):
            fixture = PilotExecutionTests()
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            with self.subTest(failure=failure), self.assertRaises((ValueError, OSError, RuntimeError)):
                fixture.benchmark_continuation(network=True, fail=failure)
            events, root, original, _ = fixture.continuation
            self.assertIn("benchmark", events)
            self.assertEqual((root / "state.json").read_bytes(), original)
            self.assertFalse((root / "benchmark_attempt_completed.json").exists())
            result, = fixture.evidence.glob("*/result.json")
            document = load_result_bundle(result.parent)
            self.assertFalse(document["acceptance"]["passed"])
            self.assertIn("artifact:" + role, document["acceptance"]["missing_evidence"])

    def test_retained_benchmark_normal_entry_both_procedures_producers_and_delete(self):
        from modules.benchmarks.result_bundle import load_result_bundle
        for ordinary in (False, True):
            for producer in ("fresh", "retained"):
                if ordinary and producer == "retained":
                    continue  # The historical software consumer supports only the stock tuple.
                for delete in (False, True):
                    with self.subTest(ordinary=ordinary, producer=producer, delete=delete):
                        case = PilotExecutionTests()
                        case.setUp()
                        self.addCleanup(case.doCleanups)
                        result = case.benchmark_continuation(ordinary=ordinary, producer=producer,
                                                             delete=delete)
                        receipt = load_result_bundle(result.parent)
                        self.assertTrue(receipt["acceptance"]["passed"])
                        self.assertEqual(receipt["deployment_teardown"]["requested"], delete)
                        events, root, _old, _dir = case.continuation
                        self.assertTrue((root / "benchmark_attempt_completed.json").exists())
                        self.assertEqual(events.count("destroy"), int(delete))
                        self.assertLess(events.index("close regctl"), events.index("identity", events.index("benchmark")))

    def test_retained_benchmark_consumes_actual_normal_producer_entries(self):
        from modules.benchmarks.result_bundle import load_result_bundle
        for producer in ("fresh", "retained"):
            with self.subTest(producer=producer):
                case = PilotExecutionTests()
                case.setUp()
                self.addCleanup(case.doCleanups)
                result = case.benchmark_continuation(producer=producer, produce_entries=True)
                self.assertTrue(load_result_bundle(result.parent)["acceptance"]["passed"])

    def test_retained_benchmark_preserves_provider_image_bindings_in_real_forwarding_contract(self):
        """A benchmark can consume authenticated provider images as it can in a fresh full run."""
        case = PilotExecutionTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        result = case.benchmark_continuation(producer="fresh", delete=True)
        self.assertTrue(result.is_file())
        self.assertEqual(case.continuation[0].count("stage"), 1)

    def test_retained_benchmark_bundle_survives_predecessor_and_source_removal(self):
        import shutil
        from modules.benchmarks.result_bundle import load_result_bundle
        case = PilotExecutionTests()
        case.setUp()
        try:
            result = case.benchmark_continuation(ordinary=True, delete=False)
            moved = self.root / "moved-retained-result"
            shutil.move(result.parent, moved)
        finally:
            case.doCleanups()
        receipt = load_result_bundle(moved)
        self.assertTrue(receipt["acceptance"]["passed"])
        role = "retained.retained.software_leg.json"
        predecessor = moved / receipt["artifacts"][role]["path"]
        predecessor.write_bytes(b"substituted predecessor")
        with self.assertRaises(ValueError):
            load_result_bundle(moved)

    def test_retained_benchmark_pre_attempt_rejections_preserve_guests_and_state(self):
        for failure in ("missing evidence", "existing attempt", "software identity", "config", "image",
                        "lock drift", "version", "service",
                        "duplicate evidence"):
            with self.subTest(failure=failure):
                case = PilotExecutionTests()
                case.setUp()
                self.addCleanup(case.doCleanups)
                with self.assertRaises(ValueError):
                    case.benchmark_continuation(producer="retained", fail=failure)
                events, root, state, _directory = case.continuation
                self.assertEqual((root / "state.json").read_bytes(), state)
                self.assertNotIn("destroy", events)
                self.assertNotIn("sshd", events)
                self.assertNotIn("stage", events)
                if failure != "existing attempt":
                    self.assertFalse((root / "benchmark_attempt.json").exists())

    def test_retained_benchmark_failures_cleanup_once_and_never_complete(self):
        from modules.benchmarks.result_bundle import load_result_bundle
        for delete in (False, True):
            for failure in ("benchmark", "missing data", "returned failure", "registry cleanup", "regctl cleanup",
                            "identity", "teardown", "state sync"):
                if failure == "teardown" and not delete:
                    continue
                with self.subTest(delete=delete, failure=failure):
                    case = PilotExecutionTests()
                    case.setUp()
                    self.addCleanup(case.doCleanups)
                    with self.assertRaises(BaseException) as caught:
                        case.benchmark_continuation(ordinary=True, delete=delete, fail=failure)
                    if failure == "benchmark":
                        self.assertIs(caught.exception, case.expected_primary)
                    events, root, _old, _directory = case.continuation
                    self.assertEqual(events.count("destroy"), int(delete))
                    self.assertFalse((root / "benchmark_attempt_completed.json").exists())
                    self.assertTrue((root / "benchmark_attempt.json").exists())
                    path, = case.evidence.glob("*/result.json")
                    receipt = load_result_bundle(path.parent)
                    self.assertFalse(receipt["acceptance"]["passed"])
                    self.assertEqual(receipt["deployment_teardown"]["requested"], delete)

    def test_retained_final_evidence_errors_preserve_primary_and_block_publication(self):
        for operation in ("mkdir", "inventory"):
            for failure in (None, "benchmark", "registry cleanup"):
                with self.subTest(operation=operation, failure=failure):
                    case = PilotExecutionTests()
                    case.setUp()
                    self.addCleanup(case.doCleanups)
                    evidence_error = OSError("retained final evidence failure")
                    original_mkdir = Path.mkdir

                    def mkdir(path, *args, **kwargs):
                        if path.name == "retained" and kwargs == {
                            "mode": 0o700, "exist_ok": True,
                        }:
                            raise evidence_error
                        return original_mkdir(path, *args, **kwargs)

                    with ExitStack() as patches:
                        if operation == "mkdir":
                            patches.enter_context(patch.object(Path, "mkdir", mkdir))
                        else:
                            patches.enter_context(patch.object(
                                pilot_execution, "_retained_artifacts", side_effect=evidence_error,
                            ))
                        with self.assertRaises(BaseException) as caught:
                            case.benchmark_continuation(ordinary=True, fail=failure)
                    if failure == "benchmark":
                        self.assertIs(caught.exception, case.expected_primary)
                    elif failure == "registry cleanup":
                        self.assertIsInstance(caught.exception, pilot_execution.PilotCleanupFailure)
                        resource, error = caught.exception.failures[0]
                        self.assertEqual(resource, "registry")
                        self.assertEqual(str(error), "registry cleanup")
                    else:
                        self.assertIs(caught.exception, evidence_error)
                    if failure is not None:
                        self.assertIs(caught.exception.__cause__, evidence_error)
                        self.assertTrue(any("evidence finalization" in note for note in
                                            caught.exception.__notes__))
                    self.assertEqual(list(case.evidence.glob("*/result.json")), [])
                    events, _root, _state, _directory = case.continuation
                    self.assertEqual(events.count("destroy"), 1)

    def fresh_case(self, *, software=False, delete=True, network=False, replay=False):
        """Resolve actual positional YAML without a benchmark or legacy configuration."""
        from input.configuration.resolve_experiment import resolve_experiment
        network = network or replay
        repo = Path(__file__).resolve().parents[2]
        environment = yaml.safe_load((repo / 'configs/profiles/environment/local-qemu.yaml')
                                     .read_bytes())
        environment['provider']['config'].update(
            base_path=str(self.base), delete_on_exit=delete, netperf=network,
            tools={key: self.raw[key] for key in ('guest_python_bundle', 'guest_python_manifest')},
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
        self.raw.update(reserved_ips=sorted(self.reserved))
        self.raw.pop('flannel_manifest', None)
        self.manifest.unlink(missing_ok=True)
        self.write_admission()
        self.fresh_native = True
        return source

    def test_generated_generic_cold_base_bootstraps_before_common_in_flat_inventory(self):
        self.fresh_case()
        self.assertEqual(self.launch.owner.base_names, ['base0_runner'])
        name = self.launch.owner.base_names[0]
        recipe = self.launch.config['qemu_base_recipes'][name]
        self.assertEqual(recipe.playbooks, ('playbooks/infrastructure/common_base_install.yml',))
        events = []
        original = self.bootstrap_python.side_effect
        def bootstrap(*args, **kwargs):
            events.append('python')
            return original(*args, **kwargs)
        self.bootstrap_python.side_effect = bootstrap
        def common(playbook, inventory_path, aliases, _known_hosts, *, check, allow_rescued):
            events.append('common')
            self.assertEqual(playbook, 'playbooks/infrastructure/common_base_install.yml')
            inventory = json.loads(inventory_path.read_bytes())
            base = inventory['all']['children']['base']
            self.assertNotIn('children', base)
            host, = base['hosts'].values()
            self.assertEqual(aliases, ('vm_1',))
            self.assertNotEqual(host['ansible_python_interpreter'], '/usr/bin/python3')
            self.assertIn('/ansible-python', host['ansible_python_interpreter'])
            self.assertFalse(check)
            self.assertTrue(allow_rescued)
            return [], []
        with patch.object(pilot_execution, 'AnsibleRunner') as runner:
            runner.return_value.run_scoped_playbook.side_effect = common
            installer = _base_installer(self.launch, self.evidence, self.bundle,
                                        pilot_execution._Progress())
            config, owner = self.launch.config, self.launch.owner
            config['ssh_pinned_host_keys'] = True
            qemu = qemu_runtime.qemu
            binding = qemu.BoundDomain('local', 'held-base', name, ('/owned/root', '/owned/seed'))
            provisioning = Mock()
            normalized = qemu_runtime.orchestration_schema.normalized_base_name(name)
            with (
                patch.object(qemu, '_controller_timezone', return_value='Etc/UTC'),
                patch.object(qemu, '_select_base_image_rebuilds', return_value=(
                    [normalized], [(owner, name, normalized, 'missing')],
                )),
                patch.object(qemu, '_domain_uuids', return_value=[]),
                patch.object(qemu, '_owner_process', return_value=[(
                    [f'Domain {name} created from fixture'], [],
                )]),
                patch.object(qemu, 'bind_new_domains', return_value=((binding,), ())),
                patch.object(qemu, 'verify_pinned_guest'),
                patch.object(qemu, '_verify_base_bindings') as held,
                patch.object(owner, 'process', side_effect=RuntimeError('timezone boundary')),
            ):
                with self.assertRaisesRegex(RuntimeError, 'timezone boundary'):
                    qemu.base_image(config, (owner,), runner=provisioning,
                                    base_installer=installer)
            self.assertEqual(provisioning.run_playbook.call_count, 1)
            self.assertEqual(provisioning.run_playbook.call_args.args[0],
                             'playbooks/infrastructure/qemu_prepare_base.yml')
            self.assertGreaterEqual(held.call_count, 2)
        self.assertEqual(events, ['python', 'common'])

    def test_fresh_phase_completion_binds_original_lock_and_durable_state(self):
        source = self.fresh_case(software=True, delete=False)
        result = self.invoke(installed_runtime=True, source=source)
        self.assertEqual(result.phase_completed, 'software')
        self.assertEqual(result.guests, 'intentionally-retained')
        self.assertEqual(result.targets, ('infrastructure', 'software'))
        self.assertEqual((result.directory / 'experiment_lock.json').read_bytes(),
                         self.selected_prepared.serialized)
        self.assertEqual((result.directory / 'deployment_state.json').read_bytes(),
                         (self.base / '.continuum/state.json').read_bytes())
        self.runtime_load.assert_not_called()
        self.effects['prepare_lock'].assert_called_once_with(self.selected_prepared.experiment)

    def test_fresh_software_access_hints_follow_retention_and_receipt_publication(self):
        source = self.fresh_case(software=True, delete=False)
        observed = []

        def hints(experiment, plan, deployment):
            receipt, = self.evidence.glob('*/phase_leg.json')
            self.assertEqual(json.loads(receipt.read_bytes())['phase_completed'], 'software')
            self.assertIn('teardown', self.events)
            self.assertIs(experiment, self.selected_prepared.experiment)
            self.assertIs(plan, self.selected_prepared.plan)
            self.assertIs(deployment, self.deployment)
            observed.append(True)

        with patch.object(pilot_execution, '_observability_access_hints', side_effect=hints):
            self.invoke(installed_runtime=True, source=source)
        self.assertEqual(observed, [True])

    def test_fresh_access_hints_require_successful_retained_software(self):
        for software, delete, failure in (
            (False, False, None), (True, True, None), (True, False, 'software'),
            (True, False, 'state sync'), (True, False, 'teardown'),
        ):
            with self.subTest(software=software, delete=delete, failure=failure):
                case = PilotExecutionTests()
                case.setUp()
                self.addCleanup(case.doCleanups)
                source = case.fresh_case(software=software, delete=delete)
                with patch.object(pilot_execution, '_observability_access_hints') as hints:
                    if failure:
                        with self.assertRaises(pilot_execution.PhaseLegFailure):
                            case.invoke(installed_runtime=True, source=source, fail=failure)
                    else:
                        case.invoke(installed_runtime=True, source=source)
                hints.assert_not_called()

    def test_fresh_access_hints_require_published_receipt(self):
        source = self.fresh_case(software=True, delete=False)
        publish = pilot_execution.write_private_receipt

        def write(path, *args, **kwargs):
            if path.name == 'phase_leg.json':
                raise OSError('receipt publication failed')
            return publish(path, *args, **kwargs)

        with (patch.object(pilot_execution, 'write_private_receipt', side_effect=write),
              patch.object(pilot_execution, '_observability_access_hints') as hints):
            with self.assertRaises(pilot_execution.PhaseLegFailure):
                self.invoke(installed_runtime=True, source=source)
        hints.assert_not_called()

    def test_observability_access_hints_use_exact_action_controller_and_scoped_ssh(self):
        from resource_manager.owned_plan import build_plan
        from infrastructure.ansible import scoped_ssh_options
        from infrastructure.orchestration_schema import guest_login_name

        repo = Path(__file__).resolve().parents[2]
        experiment = pilot_execution.resolve_experiment(
            repo / 'configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml')
        controller = replace(self.deployment.bindings[0], vm_id=1,
            name='cloud_controller_' + 'long_owner_name_' * 3, ip='192.0.2.23')
        worker = replace(controller, vm_id=2, name='worker', ip='192.0.2.24')
        deployment = replace(self.deployment, bindings=(worker, controller),
            ssh_key=self.base / "run's key", known_hosts=self.base / 'run trust')
        with self.assertLogs(level='INFO') as logs:
            pilot_execution._observability_access_hints(experiment, build_plan(experiment),
                                                       deployment)
        self.assertEqual(len(logs.records), 2)
        for record, service, port in zip(logs.records, ('Grafana', 'Prometheus'), (3000, 9090)):
            message, command = record.getMessage().split('\n')
            self.assertIn(service, message)
            self.assertIn(f'http://127.0.0.1:{port}', message)
            self.assertEqual(shlex.split(command), [
                'ssh', *scoped_ssh_options(deployment.known_hosts),
                '-i', str(deployment.ssh_key), '-N', '-o', 'ExitOnForwardFailure=yes',
                '-L', f'127.0.0.1:{port}:{controller.ip}:{port}',
                f'{guest_login_name(controller.name)}@{controller.ip}',
            ])

    def test_software_without_observability_has_no_access_hints(self):
        from resource_manager.owned_plan import build_plan

        self.fresh_case(software=True, delete=False)
        with patch.object(pilot_execution.logging, 'info') as info:
            pilot_execution._observability_access_hints(
                self.experiment, build_plan(self.experiment), self.deployment)
        info.assert_not_called()

    def test_fresh_network_evidence_survives_runtime_removal_and_result_move(self):
        source = self.fresh_case(network=True)
        self.network_capture_data = b'{"schema_version":1,"status":"complete","probes":[]}\n'
        result = self.invoke(installed_runtime=True, source=source)
        receipt = json.loads((result.directory / 'phase_leg.json').read_bytes())
        artifact = receipt['network_validation']
        self.assertEqual(artifact['sha256'],
                         'sha256:' + hashlib.sha256(self.network_capture_data).hexdigest())
        self.assertEqual(artifact['size'], len(self.network_capture_data))
        self.deployment.network_validation_path.unlink()
        moved = self.root / 'moved-network-result'
        shutil.copytree(result.directory, moved)
        self.assertEqual((moved / artifact['path']).read_bytes(), self.network_capture_data)

    def test_fresh_phase_binds_final_replay_and_rejects_missing_corrupt_or_failed_bytes(self):
        """Only the finalized complete replay report with verified cleanup can pass readback."""
        source = self.fresh_case(replay=True)
        self.network_capture_data = canonical_json({'schema_version': 1, 'status': 'complete'})+b'\n'
        self.replay_capture_data = canonical_json({
            'schema_version': 1, 'status': 'complete', 'cleanup': 'verified', 'probes': []})+b'\n'
        result = self.invoke(installed_runtime=True, source=source)
        receipt_path = result.directory/'phase_leg.json'
        receipt = json.loads(receipt_path.read_bytes())
        replay = result.directory/'replay_validation.json'
        expected = {'path': replay.name, 'size': len(self.replay_capture_data),
                    'sha256': 'sha256:'+hashlib.sha256(self.replay_capture_data).hexdigest()}
        self.assertEqual(receipt['replay_validation'], expected)
        self.assertEqual(replay.read_bytes(), self.replay_capture_data)
        prepared = self.selected_prepared
        read = lambda: pilot_execution.read_fresh_phase_result(
            result.directory, prepared, run_id=result.run_id)
        self.assertEqual(read()['replay_validation'], expected)
        replay.unlink()
        with self.assertRaises(FileNotFoundError):
            read()
        write_private_receipt(replay, b'corrupt\n', 'synthetic corruption')
        with self.assertRaises(ValueError):
            read()
        write_private_receipt(replay, json.dumps(json.loads(self.replay_capture_data), indent=2)
                              .encode()+b'\n', 'synthetic unbound bytes')
        with self.assertRaisesRegex(ValueError, 'replay_validation'):
            read()
        for changes in ({'cleanup': 'failed'}, {'status': 'failed'}, {'schema_version': True}):
            with self.subTest(changes=changes):
                raw = canonical_json({**json.loads(self.replay_capture_data), **changes})+b'\n'
                write_private_receipt(replay, raw, 'synthetic invalid replay')
                receipt['replay_validation'] = {
                    'path': replay.name, 'size': len(raw),
                    'sha256': 'sha256:'+hashlib.sha256(raw).hexdigest()}
                write_private_receipt(receipt_path, canonical_json(receipt)+b'\n',
                                      'synthetic rebound receipt')
                with self.assertRaisesRegex(ValueError, 'replay_validation'):
                    read()

    def test_missing_replay_on_primary_failure_keeps_original_failure_and_diagnostic(self):
        """A failed launch can retain explicit missing replay evidence without replacing it."""
        source = self.fresh_case(replay=True)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as raised:
            self.invoke(installed_runtime=True, source=source, fail='launch')
        result = raised.exception.completion
        self.assertEqual(str(result.primary_failure), 'launch')
        receipt = json.loads((result.directory/'phase_leg.json').read_bytes())
        self.assertIsNone(receipt['replay_validation'])
        self.assertTrue(receipt['replay_validation_missing'])

    def test_fresh_missing_network_capture_reaches_owned_rollback(self):
        source = self.fresh_case(network=True)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as raised:
            self.invoke(installed_runtime=True, source=source)
        self.assertIn('network', str(raised.exception.completion.primary_failure))
        self.assertIn('rollback', self.events)
        self.assertNotIn('software', self.events)

    def test_failed_network_capture_keeps_failure_receipt_when_snapshot_is_absent(self):
        source = self.fresh_case(network=True)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as raised:
            self.invoke(installed_runtime=True, source=source)
        result = raised.exception.completion
        receipt = json.loads((result.directory / 'phase_leg.json').read_bytes())
        self.assertIsNotNone(result.primary_failure)
        self.assertIsNone(receipt['network_validation'])
        self.assertTrue(receipt['network_validation_missing'])

    def test_benchmark_completion_requires_copied_network_artifact(self):
        self.experiment = replace(self.experiment, provider=replace(
            self.experiment.provider, config={**self.experiment.provider.config, 'netperf': True},
        ))
        self.network_capture_data = b'{"schema_version":1,"status":"complete","probes":[]}\n'
        self.invoke(installed_runtime=True)
        self.assertEqual(self.record.retained_artifacts,
                         (('infrastructure.network_validation', 'network_validation.json'),
                          ('infrastructure.guest_known_hosts', 'guest_known_hosts'),
                          ('infrastructure.invocation', 'invocation.json')))
        self.assertEqual((self.record.directory / 'network_validation.json').read_bytes(),
                         self.network_capture_data)
        self.assertEqual((self.record.directory / 'guest_known_hosts').read_bytes(),
                         b'public fixture pins\n')
        self.assertFalse(self.deployment.known_hosts.exists())

    def test_required_public_trust_role_survives_a_missing_snapshot(self):
        absent = self.evidence / 'absent'
        self.assertEqual(pilot_execution._trust_artifacts(absent), ())
        self.assertEqual(pilot_execution._trust_artifacts(absent, required=True),
                         (('infrastructure.guest_known_hosts', 'guest_known_hosts'),))

    def test_required_network_copy_cannot_disappear_after_successful_capture(self):
        source = self.fresh_case(network=True)
        self.network_capture_data = b'{"schema_version":1,"status":"complete"}\n'
        self.remove_network_snapshot = True
        with self.assertRaises(pilot_execution.PhaseLegFailure):
            self.invoke(installed_runtime=True, source=source)

    def test_benchmark_keeps_required_role_when_copied_network_file_disappears(self):
        self.experiment = replace(self.experiment, provider=replace(
            self.experiment.provider, config={**self.experiment.provider.config, 'netperf': True},
        ))
        self.network_capture_data = b'{"schema_version":1,"status":"complete"}\n'
        self.remove_network_snapshot = True
        self.invoke(installed_runtime=True)
        self.assertEqual(self.record.retained_artifacts,
                         (('infrastructure.network_validation', 'network_validation.json'),
                          ('infrastructure.guest_known_hosts', 'guest_known_hosts'),
                          ('infrastructure.invocation', 'invocation.json')))
        self.assertFalse((self.record.directory / 'network_validation.json').exists())

    def test_fresh_network_capture_rejects_other_paths_and_failed_reports(self):
        admission = load_admission(self.path)
        self.experiment = replace(self.experiment, provider=replace(
            self.experiment.provider, config={**self.experiment.provider.config, 'netperf': True},
        ))
        other = self.root / 'foreign-network.json'
        other.write_bytes(b'{"schema_version":1,"status":"complete"}')
        other.chmod(0o600)
        deployment = replace(self.deployment, network_validation_path=other)
        with self.assertRaisesRegex(ValueError, 'network'):
            pilot_execution._snapshot_fresh_network(
                self.experiment, admission, deployment, self.evidence,
            )
        expected = self.base / '.continuum/network_validation.json'
        expected.parent.mkdir(mode=0o700)
        expected.write_bytes(b'{"schema_version":1,"status":"failed"}')
        expected.chmod(0o600)
        with self.assertRaisesRegex(ValueError, 'network'):
            pilot_execution._snapshot_fresh_network(
                self.experiment, admission,
                replace(deployment, network_validation_path=expected), self.evidence,
            )

    def test_fresh_phase_error_reaches_rollback_and_preserves_exact_primary(self):
        source = self.fresh_case(software=True, delete=False)
        self.phase_failure = RuntimeError('actual software failure')
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(installed_runtime=True, source=source, fail='software')
        result = failure.exception.completion
        self.assertIs(result.primary_failure, self.phase_failure)
        self.assertIs(self.rollback_primary, self.phase_failure)
        self.assertEqual(result.phase_completed, 'infrastructure')
        self.assertEqual(result.guests, 'unverified')
        self.assertIn('qemu-rollback', result.uncertain_resources)
        self.assertTrue((result.directory / 'phase_leg.json').is_file())

    def test_fresh_state_durability_failure_keeps_last_confirmed_phase(self):
        source = self.fresh_case(software=True)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(installed_runtime=True, source=source, fail='state sync')
        result = failure.exception.completion
        self.assertIsInstance(result.primary_failure, ReceiptDurabilityError)
        self.assertEqual(result.phase_completed, 'infrastructure')
        self.assertEqual(json.loads((result.directory / 'deployment_state.json').read_bytes())[
            'phase_completed'], 'infrastructure')

    def test_generic_base_exception_rejects_wrong_scope_recipe_pins_and_identity(self):
        self.fresh_case()
        launch = self.launch
        name = launch.owner.base_names[0]
        recipe = launch.config['qemu_base_recipes'][name]
        install = _base_installer(launch, self.evidence, self.bundle, pilot_execution._Progress())
        variants = [BaseRecipe(recipe.playbooks, {**recipe.variables, key: 'wrong'})
                    for key in python_bootstrap.cache_identity()]
        variants.append(BaseRecipe(('playbooks/resource_manager/endpoint_base_install.yml',
                                    *recipe.playbooks), recipe.variables))
        with patch.object(pilot_execution, 'AnsibleRunner') as runner:
            for bad in variants:
                with self.subTest(recipe=bad):
                    launch.config['qemu_base_recipes'] = {name: bad}
                    with self.assertRaisesRegex(ValueError, 'admitted tier'):
                        install(launch.owner, name, launch.owner.base_ips[0], bad)
            launch.config['qemu_base_recipes'] = {name: recipe}
            for targets in (['infrastructure', 'software'], ['software']):
                launch.config['domains']['run']['targets'] = targets
                with self.assertRaisesRegex(ValueError, 'admitted tier'):
                    install(launch.owner, name, launch.owner.base_ips[0], recipe)
            launch.config['domains']['run']['targets'] = ['infrastructure']
            launch.config['canonical_orchestrator'] = object()
            with self.assertRaisesRegex(ValueError, 'admitted tier'):
                install(launch.owner, name, launch.owner.base_ips[0], recipe)
            launch.config['canonical_orchestrator'] = None
            with self.assertRaisesRegex(ValueError, 'unadmitted'):
                install(launch.owner, name, '192.168.90.99', recipe)
            with self.assertRaisesRegex(ValueError, 'unadmitted'):
                install(Mock(), name, launch.owner.base_ips[0], recipe)
            runner.assert_not_called()
            self.bootstrap_python.assert_not_called()

    def test_fresh_phase_images_and_inner_cleanup_fail_before_retention(self):
        self.experiment = replace(self.experiment, benchmark=None,
            run=replace(self.experiment.run, targets=('infrastructure', 'software')),
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, 'delete_on_exit': False,
            }))
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(installed_runtime=True, fail='cleanup')
        result = failure.exception.completion
        self.assertEqual({name for name, _ in result.cleanup_failures}, {'forwards', 'registry'})
        self.assertEqual(self.events[-3:], ['close forwards', 'close registry', 'rollback'])
        self.assertEqual(result.guests, 'unverified')
        self.assertEqual(result.cleanup, 'failed')
        self.assertIs(self.rollback_primary, result.primary_failure)
        self.assertTrue(all(image.owner.startswith('software.module:')
                            for image in self.selected_prepared.plan.image_declarations))
        self.runtime_load.assert_not_called()

    def test_fresh_snapshot_failure_keeps_confirmed_phase_and_original_error(self):
        source = self.fresh_case(software=True, delete=False)
        write = pilot_execution.write_private_receipt
        error = OSError('software snapshot')
        def save(path, raw, label):
            if label == 'state snapshot' and json.loads(raw)['phase_completed'] == 'software':
                raise error
            return write(path, raw, label)
        with patch.object(pilot_execution, 'write_private_receipt', side_effect=save):
            with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
                self.invoke(installed_runtime=True, source=source)
        result = failure.exception.completion
        self.assertIs(result.primary_failure, error)
        self.assertEqual(result.phase_completed, 'software')
        self.assertEqual(result.guests, 'unverified')
        self.assertEqual(json.loads((result.directory / 'deployment_state.json').read_bytes())[
            'phase_completed'], 'infrastructure')

    def test_fresh_receipt_failure_preserves_primary_and_truthful_retained_outcome(self):
        for failed_software in (False, True):
            with self.subTest(failed_software=failed_software):
                source = self.fresh_case(software=True, delete=False)
                write = pilot_execution.write_private_receipt
                publication = OSError('phase receipt')
                primary = RuntimeError('software failure')
                self.phase_failure = primary
                def save(path, raw, label):
                    if label == 'phase leg':
                        raise publication
                    return write(path, raw, label)
                with patch.object(pilot_execution, 'write_private_receipt', side_effect=save):
                    with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
                        self.invoke(installed_runtime=True, source=source,
                                    fail='software' if failed_software else None)
                result = failure.exception.completion
                self.assertIs(result.primary_failure, primary if failed_software else publication)
                self.assertEqual(result.guests, 'unverified' if failed_software
                                 else 'intentionally-retained')
                self.assertFalse((result.directory / 'phase_leg.json').exists())
                # A second fresh invocation requires its own empty admitted base root.
                shutil.rmtree(self.base / '.continuum')

    def test_fresh_existing_invocation_is_rejected_without_publication_or_deployment(self):
        source = self.fresh_case()
        identity = UUID(int=101)
        existing = self.evidence / identity.hex
        existing.mkdir(mode=0o700)
        (existing / 'unrelated').write_bytes(b'preserve')
        with patch.object(pilot_execution, 'uuid4', return_value=identity):
            with self.assertRaises(FileExistsError):
                self.invoke(installed_runtime=True, source=source)
        self.assertEqual(list(existing.iterdir()), [existing / 'unrelated'])
        self.assertEqual(self.events, [])

    def test_fresh_primary_and_every_cleanup_error_remain_independent(self):
        self.experiment = replace(self.experiment, benchmark=None,
            run=replace(self.experiment.run, targets=('infrastructure', 'software')),
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, 'delete_on_exit': False,
            }))
        self.phase_failure = RuntimeError('primary software failure')
        self.fail_inner_cleanup = self.fail_rollback = True
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(installed_runtime=True, fail='software')
        result = failure.exception.completion
        self.assertIs(result.primary_failure, self.phase_failure)
        self.assertEqual({name for name, _ in result.cleanup_failures},
                         {'forwards', 'registry', 'qemu-rollback'})
        self.assertEqual(result.phase_completed, 'infrastructure')
        self.assertEqual(result.guests, 'unverified')

    def test_fresh_transport_cleanup_failure_precedes_retained_identity(self):
        self.experiment = replace(self.experiment, benchmark=None,
            run=replace(self.experiment.run, targets=('infrastructure', 'software')),
            provider=replace(self.experiment.provider, config={
                **self.experiment.provider.config, 'delete_on_exit': False,
            }))
        self.fail_transport_cleanup = True
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(installed_runtime=True)
        result = failure.exception.completion
        self.assertEqual(self.events[-2:], ['close regctl', 'rollback'])
        self.assertEqual([name for name, _ in result.cleanup_failures], ['regctl'])
        self.assertEqual(result.cleanup, 'failed')
        self.assertEqual(result.guests, 'unverified')

    def test_fresh_guest_uncertainty_does_not_invent_temporary_resources(self):
        source = self.fresh_case()
        primary = RuntimeError('guest interpreter bootstrap')
        self.bootstrap_python.side_effect = primary
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(installed_runtime=True, source=source)
        result = failure.exception.completion
        self.assertIs(result.primary_failure, primary)
        self.assertEqual(result.cleanup, 'verified')
        self.assertEqual(result.guests, 'unverified')
        self.assertTrue(any(name.startswith('guest-python:') for name in result.uncertain_resources))

    def test_fresh_software_final_identity_failure_cannot_claim_retention(self):
        source = self.fresh_case(software=True, delete=False)
        with self.assertRaises(pilot_execution.PhaseLegFailure) as failure:
            self.invoke(installed_runtime=True, source=source, fail='teardown')
        result = failure.exception.completion
        self.assertEqual(result.phase_completed, 'software')
        self.assertEqual(result.deployment_teardown, 'unverified')
        self.assertEqual(result.guests, 'unverified')

    def test_named_unsupported_phase_routes_reject_before_runtime_or_effects(self):
        experiments = (
            replace(self.experiment, benchmark=None,
                    run=replace(self.experiment.run, targets=('infrastructure',))),
            replace(self.experiment, run=replace(self.experiment.run,
                targets=('software', 'benchmark'), required_prior_phase='infrastructure')),
        )
        for experiment in experiments:
            with (
                self.subTest(targets=experiment.run.targets),
                patch.object(pilot_execution, 'resolve_experiment', return_value=experiment),
                patch('modules.runtime_dispatch.load_benchmark_runtime') as benchmark,
                patch.object(pilot_execution, 'RegctlTransport') as transport,
                patch.object(qemu_runtime, 'prepare') as prepare,
            ):
                with self.assertRaisesRegex(ValueError, 'requires retained preparation|retained benchmark'):
                    run_pilot('case.yaml', self.path, repo_root=Path(__file__).resolve().parents[2],
                              attest_sshd=Mock())
                benchmark.assert_not_called()
                transport.assert_not_called()
                prepare.assert_not_called()
        self.assertEqual(list(self.evidence.iterdir()), [])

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
        self.evidence = self.base.with_name(self.base.name + '-results')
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
            if not self.deployment.known_hosts.exists():
                write_private_receipt(self.deployment.known_hosts, b'public fixture pins\n', 'pins')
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
            if not self.deployment.known_hosts.exists():
                write_private_receipt(self.deployment.known_hosts, b'public fixture pins\n', 'pins')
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
                "fixture.yaml", load_admission(self.path, retained=software), repo_root=Path(__file__).resolve().parents[2], attest_sshd=attest,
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
        self.assertCountEqual(self.python_events, [g.name for g in self.deployment.bindings])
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
        self.assertEqual(completion.uncertain_resources, tuple(
            f"guest-python:{guest.name}@{guest.ip}" for guest in self.deployment.bindings))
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
        self.assertEqual(getattr(primary, '__notes__'), ["original remote uncertainty"])
        self.assertIs(self.record.primary_failure, primary)
        self.assertEqual(self.record.uncertain_resources, (
            f"guest-python:{failing.name}@{failing.ip}",
        ))
        self.assertIsNone(self.record.phase_completed)
        self.assertNotIn("registry", self.events)
        self.assertIn("teardown", self.events)
        receipts = list(self.record.directory.glob("python-vm-*.json"))
        rows = [json.loads(path.read_bytes()) for path in receipts]
        self.assertEqual({row['guest_binding']['uuid'] for row in rows},
                         {guest.uuid for guest in self.deployment.bindings if guest != failing})
        self.assertTrue(all(row['installation']['mapped_files'] == [] for row in rows))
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
        rows = [json.loads(path.read_bytes())
                for path in completion.directory.glob('python-vm-*.json')]
        self.assertEqual({row['guest_binding']['uuid'] for row in rows},
                         {guest.uuid for guest in self.deployment.bindings if guest != failing})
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
        resources = self.experiment.infrastructure.resources
        endpoint = next(vm for vm in resources if vm.tier == 'endpoint')
        self.experiment = replace(self.experiment, infrastructure=replace(
            self.experiment.infrastructure,
            resources=(*resources, replace(endpoint, vm_id=max(vm.vm_id for vm in resources) + 1)),
        ))
        with self.assertRaisesRegex(ValueError, "one controller"):
            self.invoke_retained()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def write_admission(self):
        self.path.write_text(json.dumps(self.raw), encoding="utf-8")
        self.path.chmod(0o600)

    def test_v2_admits_foreign_roots_lexically_and_v1_rejects_extra_authority(self):
        row = {'owner_id': 'matthijs@worker', 'uid': 1004, 'machine_id': 'b' * 32,
               'real_root': '/not-present-on-controller/worker-root', 'libvirt_uid': 64055}
        self.raw.update(schema_version=2, physical_hosts=[row])
        self.write_admission()
        admission = load_admission(self.path)
        self.assertEqual(admission.physical_hosts, (qemu_runtime.OwnerAdmission(
            row['owner_id'], 1004, 'b' * 32, Path(row['real_root']), 64055),))
        for changed in ({'uid': True}, {'owner_id': []}, {'real_root': '/tmp/../other'},
                        {'machine_id': 'wrong'}, {'libvirt_uid': 1004}):
            with self.subTest(changed=changed):
                self.raw['physical_hosts'] = [{**row, **changed}]
                self.write_admission()
                with self.assertRaises(ValueError):
                    load_admission(self.path)
        self.raw.update(schema_version=1, physical_hosts=[row])
        self.write_admission()
        with self.assertRaisesRegex(ValueError, 'schema version 2'):
            load_admission(self.path)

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
                    prepare_for_resume=targets == ("infrastructure",),
                ))
                prepared = Mock(experiment=experiment)
                with (
                    patch.object(pilot_execution, "resolve_experiment", return_value=experiment)
                    as resolve,
                    patch.object(pilot_execution, "prepare_lock", return_value=prepared) as prepare,
                    patch.object(pilot_execution, "_run_retained_experiment", create=True)
                    as retained,
                    patch.object(pilot_execution, "prepare_invocation") as admission,
                    patch("modules.runtime_dispatch.load_benchmark_runtime") as load,
                ):
                    result = _run_pilot(
                        "case.yaml", None, repo_root=self.root,
                        attest_sshd=Mock(),
                    )
                self.assertIs(result, retained.return_value)
                resolve.assert_called_once_with("case.yaml")
                prepare.assert_called_once_with(experiment)
                self.assertEqual(retained.call_args.args, (experiment, prepared, admission.return_value))
                admission.assert_called_once_with(experiment, output_dir=None, repo_root=self.root, prepared=prepared)
                load.assert_not_called()

    def test_partial_callbacks_fail_before_resolution(self):
        for callback in ("run_benchmark", "finalize_result", "benchmark_success_type"):
            with (
                self.subTest(callback=callback),
                patch.object(pilot_execution, "resolve_experiment") as resolve,
                patch.object(pilot_execution, "_run_retained_experiment") as retained,
                self.assertRaisesRegex(ValueError, "callback"),
            ):
                _run_pilot(
                    "case.yaml", None, repo_root=self.root,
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
            patch.object(pilot_execution, "prepare_invocation",
                         side_effect=ValueError("stop before host effects")) as admission,
            self.assertRaisesRegex(ValueError, "stop before host effects"),
        ):
            _run_pilot(
                "case.yaml", None, repo_root=self.root, attest_sshd=Mock(),
            )
        resolve.assert_called_once_with("case.yaml")
        prepare.assert_called_once_with(self.experiment)
        load.assert_called_once_with(prepared, repo_root=self.root)
        admission.assert_called_once_with(self.experiment, output_dir=None, repo_root=self.root, prepared=prepared)
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_installed_runtime_rejection_precedes_host_effects(self):
        with (
            patch.object(pilot_execution, "resolve_experiment", return_value=self.experiment),
            patch("modules.runtime_dispatch.load_benchmark_runtime",
                  side_effect=ValueError("runtime preflight")),
            patch.object(pilot_execution, "prepare_invocation") as admission,
            self.assertRaisesRegex(ValueError, "runtime preflight"),
        ):
            _run_pilot(
                "case.yaml", None, repo_root=self.root, attest_sshd=Mock(),
            )
        admission.assert_not_called()
        self.assertEqual(self.events, [])
        self.assertEqual(list(self.evidence.iterdir()), [])

    def test_admission_rejects_a_writable_untrusted_ancestor(self):
        self.root.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "untrusted ancestor"):
            _trusted_ancestors(self.root)

    def test_base_output_retains_verbatim_vectors_after_scratch_cleanup(self):
        """Completed base plays retain exact line vectors outside temporary inventory."""
        self.fresh_case()
        name = self.launch.owner.base_names[0]
        recipe = self.launch.config['qemu_base_recipes'][name]
        vectors = (["fatal: [vm_1]: FAILED! => ", "    msg: fixture unavailable", "",
                    "PLAY RECAP *********************************************************************",
                    "vm_1 : ok=2 changed=1 unreachable=0 failed=0 skipped=0 rescued=1 ignored=0"],
                   ["[WARNING] retained warning\n"])
        install = _base_installer(self.launch, self.evidence, self.bundle,
                                  pilot_execution._Progress())
        with patch.object(pilot_execution, 'AnsibleRunner') as runner:
            runner.return_value.run_scoped_playbook.return_value = vectors
            install(self.launch.owner, name, self.launch.owner.base_ips[0], recipe)
        receipts = list(self.evidence.glob('base-play-*.json'))
        self.assertEqual(len(receipts), 1)
        receipt = json.loads(receipts[0].read_bytes())
        self.assertEqual(receipt['stdout'], vectors[0])
        self.assertEqual(receipt['stderr'], vectors[1])
        self.assertEqual(receipt['owner_index'], 0)
        self.assertEqual(receipt['owner'], self.launch.owner.name)
        self.assertEqual(receipt['base'], name)
        self.assertEqual(receipt['playbook'], 'playbooks/infrastructure/common_base_install.yml')
        self.assertEqual(receipt['playbook_ordinal'], 0)
        self.assertEqual(receipts[0].stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(self.evidence.glob('base-install-*')))
        self.assertNotIn('variables', receipt)
        self.assertNotIn('ssh_key', receipt)

    def test_base_output_failure_retains_full_vectors_and_preserves_primary(self):
        """A failed command retains its full vectors before strict validation propagates."""
        self.fresh_case()
        name = self.launch.owner.base_names[0]
        recipe = self.launch.config['qemu_base_recipes'][name]
        vectors = ([f'line {index}\n' for index in range(130)], ['ERROR! command failed\n'])
        install = _base_installer(self.launch, self.evidence, self.bundle,
                                  pilot_execution._Progress())
        with (patch.object(pilot_execution, 'AnsibleRunner') as runner,
              self.assertLogs(level='ERROR'),
              self.assertRaises(SystemExit) as failure):
            runner.return_value.run_scoped_playbook.return_value = vectors
            install(self.launch.owner, name, self.launch.owner.base_ips[0], recipe)
        self.assertEqual(failure.exception.code, 1)
        receipt, = self.evidence.glob('base-play-*.json')
        self.assertEqual(json.loads(receipt.read_bytes())['stdout'], vectors[0])
        self.assertEqual(json.loads(receipt.read_bytes())['stderr'], vectors[1])
        self.assertFalse(list(self.evidence.glob('base-install-*')))

    def test_base_output_writer_failure_is_fatal_and_preserves_command_failure(self):
        """Receipt failures are fatal without replacing an existing command failure."""
        self.fresh_case()
        name = self.launch.owner.base_names[0]
        recipe = self.launch.config['qemu_base_recipes'][name]
        install = _base_installer(self.launch, self.evidence, self.bundle,
                                  pilot_execution._Progress())
        actual_writer = pilot_execution.write_private_receipt
        secondary = OSError('output receipt unavailable')
        def write(path, *args):
            if path.name.startswith('base-play-'):
                raise secondary
            return actual_writer(path, *args)
        rescued = (["fatal: [vm_1]: FAILED! => ", "PLAY RECAP ****************",
                    "vm_1 : ok=2 changed=1 unreachable=0 failed=0 skipped=0 rescued=1 ignored=0"],
                   [])
        for primary in (None, SystemExit(1), RuntimeError('output checking failed')):
            with self.subTest(primary=primary):
                validate = primary if primary is not None else pilot_execution.check_output
                with (patch.object(pilot_execution, 'AnsibleRunner') as runner,
                      patch.object(pilot_execution, 'write_private_receipt', side_effect=write),
                      patch.object(pilot_execution, 'check_output', side_effect=validate),
                      self.assertRaises(BaseException) as failure):
                    runner.return_value.run_scoped_playbook.return_value = rescued
                    install(self.launch.owner, name, self.launch.owner.base_ips[0], recipe)
                self.assertIs(failure.exception, primary if primary is not None else secondary)
                if primary is not None:
                    self.assertTrue(any('output receipt unavailable' in note
                                        for note in getattr(primary, '__notes__', ())))

    def test_base_callback_writes_only_one_verified_slot_inventory(self):
        name = "base_cloud_kubernetes_fixture"
        address = "192.168.90.2"
        owner = Mock(base_names=[name], base_ips=[address])
        owner.name = 'local'
        recipe = BaseRecipe(
            ("playbooks/resource_manager/k8s_base_install.yml",
             "playbooks/infrastructure/common_base_install.yml"), {"registry_ip": ""}
        )
        launch = Mock(owner=owner, owners=(owner,), config={
            "qemu_base_recipes": {name: recipe},
            "ssh_key": "/private/key", "ssh_known_hosts_file": "/private/known_hosts",
        })
        install = _base_installer(launch, self.evidence, self.bundle, pilot_execution._Progress())
        expected = []

        def capture(_playbook, path, aliases, known_hosts, *, check, allow_rescued):
            expected.append(json.loads(path.read_bytes()))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(aliases, ("vm_1",))
            self.assertEqual(known_hosts, "/private/known_hosts")
            self.assertFalse(check)
            self.assertTrue(allow_rescued)
            return [], []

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
        receipts = [json.loads(path.read_bytes())
                    for path in sorted(self.evidence.glob('base-play-*.json'))]
        self.assertEqual([receipt['playbook'] for receipt in receipts], list(recipe.playbooks))
        self.assertEqual([receipt['playbook_ordinal'] for receipt in receipts], [0, 1])

    def invoke(self, *, fail=None, installed_runtime=False, source=None, cli=False,
               real_flannel=False):
        phase_only = self.experiment.benchmark is None and 'infrastructure' in (
            self.experiment.run.targets) and not self.experiment.run.prepare_for_resume
        self.staged, self.forward_context = (), None
        actual_software = pilot_execution.execute_software
        actual_recipes = pilot_execution._base_recipes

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
                if fail == "base preflight" else actual_recipes if phase_only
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
                import continuum
                stack.enter_context(patch(
                    "modules.infrastructure.qemu.sshd_admission.attest_sshd", side_effect=verify,
                ))
                stack.enter_context(patch.object(pilot_execution, 'prepare_invocation',
                    side_effect=lambda *_args, **_kwargs: load_admission(self.path)))
                return continuum.cli([str(source)])
            return run_pilot(
                source or Path("experiment.yaml"), self.path,
                repo_root=Path(__file__).resolve().parents[2],
                attest_sshd=verify, **callbacks,
            )

    def test_normal_fresh_entry_passes_exact_remote_admission_into_runtime(self):
        row = {'owner_id': 'runner@worker', 'uid': 1004, 'machine_id': 'b' * 32,
               'real_root': '/worker-only/run', 'libvirt_uid': 64055}
        self.raw.update(schema_version=2, physical_hosts=[row])
        self.write_admission()
        self.experiment = replace(self.experiment, provider=replace(self.experiment.provider,
            config={**self.experiment.provider.config,
                    'external_physical_machines': ['runner@worker']}))
        self.invoke()
        self.assertEqual(self.effects['qemu_runtime.prepare'].call_args.kwargs[
            'owner_admissions'], (qemu_runtime.OwnerAdmission(
                row['owner_id'], row['uid'], row['machine_id'], Path(row['real_root']),
                row['libvirt_uid']),))
        self.assertIn('deploy', self.events)
        self.assertIn('teardown', self.events)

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

    def kubecontrol_case(self):
        """Resolve an actual kubecontrol selection with explicit inert artifact pins."""
        from input.configuration.resolve_experiment import resolve_experiment
        from tests.unit.test_kubecontrol_inputs import KubecontrolInputTests
        documents = {
            'environment': {'kind': 'ContinuumEnvironment', 'schema_version': 1,
                            'provider': {'name': 'qemu', 'config': {'base_path': str(self.base)}}},
            'software': {'kind': 'ContinuumSoftware', 'schema_version': 1, 'software': {
                'modules': [{'id': 'columbo', 'type': 'kubecontrol',
                             'assign_to': {'match': {'tier': 'cloud'}},
                             'config': KubecontrolInputTests().options()}]}},
            'case': {'kind': 'ContinuumExperiment', 'schema_version': 1,
                     'use': {'environment': './environment.yaml', 'software': './software.yaml'},
                     'run': {'targets': ['infrastructure', 'software']},
                     'infrastructure': {'clusters': [{'id': 'cloud', 'tier': 'cloud',
                         'resources': {'vms': {'count': 2, 'spec': {
                             'cores': 2, 'memory_gb': 4, 'cpu_quota': 1.0}}}}]}},
        }
        for name, document in documents.items():
            (self.root / (name + '.yaml')).write_text(yaml.safe_dump(document))
        return resolve_experiment(self.root / 'case.yaml')

    def test_kubecontrol_requires_an_admitted_flannel_manifest(self):
        """The delegated Kubernetes backend cannot receive an absent Flannel asset."""
        experiment = self.kubecontrol_case()
        admission = replace(load_admission(self.path), flannel_manifest=None)
        with self.assertRaisesRegex(ValueError, 'admitted flannel_manifest'):
            pilot_execution._software_flannel(experiment, admission)

    def test_kubecontrol_forwards_only_pinned_admitted_flannel_bytes(self):
        """Read the admitted file and enforce its release pin before forwarding bytes."""
        experiment = self.kubecontrol_case()
        admission = load_admission(self.path)
        contents = self.manifest.read_bytes()
        with patch.object(pilot_execution, 'FLANNEL_MANIFEST_SHA256',
                          hashlib.sha256(contents).hexdigest()):
            self.assertEqual(pilot_execution._software_flannel(experiment, admission), contents)
            self.manifest.write_bytes(b'changed after admission')
            with self.assertRaisesRegex(ValueError, 'exact release hash'):
                pilot_execution._software_flannel(experiment, admission)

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
                    extra = tuple(replace(worker, vm_id=vm_id, index_in_cluster=vm_id - 2)
                                  for vm_id in range(5, 15))
                    modified = (*resources, *extra)
                    modules = replace(kube, assigned_vm_ids=(
                        *kube.assigned_vm_ids, *(vm.vm_id for vm in extra))), endpoint
                    benchmark = replace(
                        original.benchmark,
                        assigned_vm_ids=(*original.benchmark.assigned_vm_ids,
                                         *(vm.vm_id for vm in extra)),
                    )
                else:
                    extra = tuple(replace(resources[-1], vm_id=vm_id, index_in_cluster=vm_id - 2)
                                  for vm_id in range(5, 12))
                    modified = (*resources, *extra)
                    modules = kube, replace(endpoint, assigned_vm_ids=(
                        *endpoint.assigned_vm_ids, *(vm.vm_id for vm in extra)))
                    benchmark = original.benchmark
                self.experiment = replace(
                    original,
                    infrastructure=replace(original.infrastructure, resources=modified),
                    software=modules, benchmark=benchmark,
                )
                with self.assertRaisesRegex(ValueError, "one controller.*eight endpoints"):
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
        for selected in (5000, 51193):
            with self.subTest(selected=selected), \
                 patch.object(owned_registry, "_check_image", return_value="image") as image, \
                 patch.object(owned_registry, "_assert_port_available") as port:
                self.assertEqual(owned_registry.preflight_owned_registry(selected), "image")
                image.assert_called_once_with()
                port.assert_called_once_with(selected)
                port.side_effect = ValueError('registry port unavailable')
                with self.assertRaisesRegex(ValueError, 'registry port unavailable'):
                    owned_registry.preflight_owned_registry(selected)

    def test_normal_preparation_uses_configured_registry_port_in_admission_and_base_recipe(self):
        for selected, expected in ((None, 5000), (51193, 51193)):
            with self.subTest(selected=selected):
                config = dict(self.experiment.provider.config)
                if selected is not None:
                    config['registry_port'] = selected
                experiment = replace(self.experiment, provider=replace(
                    self.experiment.provider, config=config))
                local = SimpleNamespace(owner_id='local', uid=os.geteuid(),
                    machine_id=self.raw['machine_id'], libvirt_uid=1001)
                with (
                    patch.object(pilot_execution, 'validate_workspace', return_value=self.base),
                    patch.object(pilot_execution, 'output_root', return_value=self.evidence),
                    patch.object(pilot_execution, 'consumed_tools', return_value={
                        'guest_python_bundle': self.python_bundle,
                        'guest_python_manifest': self.python_manifest}),
                    patch.object(pilot_execution, '_validate_host'),
                    patch.object(pilot_execution, '_admitted_capacities', return_value=()),
                    patch.object(qemu_runtime, 'observe_owners', return_value=(local,)),
                    patch.object(qemu_runtime, 'inspect_workspace_cache'),
                    patch.object(qemu_runtime, 'plan', return_value=self.launch) as plan,
                ):
                    admission = pilot_execution.prepare_invocation(
                        experiment, repo_root=Path(__file__).resolve().parents[2])
                self.assertEqual(admission.registry_port, expected)
                before = plan.call_args.kwargs['base_recipes']
                after = _base_recipes(experiment, prepare_lock(experiment), admission,
                                      repo_root=Path(__file__).resolve().parents[2])
                self.assertEqual(before, after)
                self.assertEqual(before['k8s-main'].variables['registry_ip'],
                                 f'127.0.0.1:{expected}')

    def test_base_recipe_rejects_registry_port_different_from_resolved_configuration(self):
        admission = replace(load_admission(self.path), registry_port=51193)
        with self.assertRaisesRegex(ValueError, 'registry port.*configuration'):
            _base_recipes(self.experiment, prepare_lock(self.experiment), admission,
                          repo_root=Path(__file__).resolve().parents[2])

    def test_shared_registry_uses_original_software_images_without_a_daemon_lifecycle(self):
        namespace = 'continuum/course'
        experiment = replace(self.experiment, provider=replace(
            self.experiment.provider, config={**self.experiment.provider.config,
                                              'registry_namespace': namespace}))
        prepared = prepare_lock(experiment)
        admission = replace(load_admission(self.path), registry_namespace=namespace)
        with (
            ExitStack() as stack,
            patch.object(pilot_execution, 'preflight_shared_registry') as preflight,
            patch.object(pilot_execution, 'preflight_owned_registry') as owned_preflight,
            patch.object(pilot_execution, 'owned_registry') as owned,
        ):
            pilot_execution._preflight_registry(admission, prepared)
            registry = pilot_execution._enter_registry(
                stack, admission, prepared, self.evidence, uuid4(), None)
        expected = tuple(image for phase in prepared.plan.phases if phase.phase == 'software'
                         for image in phase.images)
        self.assertTrue(expected)
        self.assertEqual(registry, pinned_image_registry.SharedRegistry(
            '127.0.0.1:5000', namespace, expected))
        self.assertEqual(preflight.call_count, 2)
        owned_preflight.assert_not_called()
        owned.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'registry differs'):
            pilot_execution._shared_registry(replace(admission, registry_namespace=None), prepared)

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
            repo_root=root, username="runner", base_recipes=recipes,
        )
        slots = launch.config["qemu_base_recipes"]
        cloud = next(recipe for name, recipe in slots.items() if name.startswith("base_cloud_"))
        self.assertEqual(cloud.variables[key], "1.27.0-2.1")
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
