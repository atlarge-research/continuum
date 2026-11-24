"""Offline tests for exact guest software scope and Kubernetes readiness."""

from dataclasses import replace
import hashlib
import json
import re
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import yaml

from infrastructure.ansible import AnsibleRunner, scoped_ssh_options
from infrastructure.machine import Machine
from infrastructure.oci_image_identity import BlobDescriptor, ImageIdentity, LeafManifest
from infrastructure.pinned_image_registry import (
    OwnedRegistry, SharedRegistry, StagedImage, PreparedImageBatch,
)
from infrastructure.registry_forwarding import RegistryForwards
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.infrastructure.qemu import python_bootstrap
from modules.software.phase_execution import execute_software, retained_query
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.software.kubernetes import runtime as kubernetes_runtime
from modules.software.kubernetes.runtime_assets import (
    FLANNEL_CONTAINERS,
    FLANNEL_PINS,
    KUBE_IMAGE_SLOTS,
    KubernetesAssets,
    RuntimeImage,
    check_containerd_config,
    check_cri_image,
    check_kubeadm_aliases,
    check_pause_container,
    render_flannel,
    retained_kubernetes_assets,
    prepare_kubernetes_assets,
)
from resource_manager.kubernetes.kubernetes import check_scoped_nodes
from resource_manager.owned_plan import build_plan
from tests.unit import test_owned_plan


_KUBEADM_ETCD_FALLBACK = (
    "W1114 18:52:54.337059 1642821 images.go:80] could not find officially supported "
    "version of etcd for Kubernetes v1.27.0, falling back to the nearest etcd version (3.5.7-0)"
)


class KubeadmImageWarningTests(unittest.TestCase):
    """Keep the single pinned image-list warning exception bound to verified assets."""

    def setUp(self):
        self.authority = "127.0.0.1:5000"
        suffixes = (
            "kube-apiserver:v1.27.0", "kube-controller-manager:v1.27.0",
            "kube-scheduler:v1.27.0", "etcd:3.5.7-0", "kube-proxy:v1.27.0",
            "coredns/coredns:v1.10.1", "pause:3.9",
        )
        self.aliases = [f"{self.authority}/{suffix}" for suffix in suffixes]
        self.assets = KubernetesAssets(self.authority, tuple(
            RuntimeImage(slot[0], alias, "sha256:" + "a" * 64, "sha256:" + "b" * 64, (1,))
            for slot, alias in zip(KUBE_IMAGE_SLOTS, self.aliases)
        ), "fixture")
        self.arguments = (
            "kubeadm", "config", "images", "list", "--kubernetes-version", "v1.27.0",
            "--image-repository", self.authority,
        )

    def test_binary_build_version_preserves_resolved_image_alias_version(self):
        """Custom builds must match exactly while image aliases retain their upstream version."""
        build = "v1.27.0-16+1b4ffff113e941.r03corr1"
        query = Mock(side_effect=[[], [build], self.aliases])
        kubernetes_runtime._preflight_kubeadm(  # pylint: disable=protected-access
            query, "controller", "v1.27.0", self.assets, expected_binary_version=build,
        )
        self.assertEqual(query.call_args.args, ("controller", self.arguments))
        for installed, expectation in ((build, None), ("v1.27.0", build),
                                       (build+".other", build)):
            query = Mock(side_effect=[[], [installed]])
            with self.subTest(installed=installed), self.assertRaisesRegex(ValueError, "version"):
                kubernetes_runtime._preflight_kubeadm(  # pylint: disable=protected-access
                    query, "controller", "v1.27.0", self.assets,
                    expected_binary_version=expectation,
                )
            self.assertEqual(query.call_count, 2)

    def query(self, errors, *, arguments=None, output=None, assets=None):
        """Run the real query boundary with controlled transport output."""
        runner = Mock(spec=AnsibleRunner)
        runner.run_command.return_value = (self.aliases if output is None else output, errors)
        return kubernetes_runtime._query(  # pylint: disable=protected-access
            runner, SimpleNamespace(vm_id=1, name="cloud1_runner", ip="192.0.2.1"),
            Path("/key"), Path("/known_hosts"),
            self.arguments if arguments is None else arguments,
            assets=self.assets if assets is None else assets,
        )

    def test_warning_rejects_other_stderr_and_failure_markers(self):
        """A warning never excuses unknown stderr, timeout or nonzero command failure."""
        for errors in (
            [_KUBEADM_ETCD_FALLBACK.replace("v1.27.0", "v1.26.0")],
            [_KUBEADM_ETCD_FALLBACK.replace("3.5.7-0", "3.5.6-0")],
            [_KUBEADM_ETCD_FALLBACK.replace("images.go:80", "images.go:81")],
            ["unexpected warning"],
            [_KUBEADM_ETCD_FALLBACK, "unexpected warning"],
            [_KUBEADM_ETCD_FALLBACK, "Command exited with non-zero return code 1: kubeadm"],
            [_KUBEADM_ETCD_FALLBACK, "Command timed out after 30.000s: kubeadm"],
            [_KUBEADM_ETCD_FALLBACK, _KUBEADM_ETCD_FALLBACK],
        ):
            with self.subTest(errors=errors), self.assertRaises(ValueError):
                self.query(errors)

    def test_warning_is_limited_to_exact_pinned_image_list_command(self):
        """Version reads, mutations and changed image-list arguments stay strict."""
        for arguments in (
            ("kubeadm", "version", "-o", "short"),
            ("kubeadm", "init"),
            (*self.arguments, "--v=5"),
            (*self.arguments[:5], "v1.28.0", *self.arguments[6:]),
            (*self.arguments[:-1], "127.0.0.1:9999"),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                self.query([_KUBEADM_ETCD_FALLBACK], arguments=arguments)

    def test_warning_cannot_hide_missing_duplicate_or_changed_image_aliases(self):
        """Every accepted warning still requires exactly the seven verified stdout aliases."""
        for output in (
            self.aliases[:-1], self.aliases + [self.aliases[0]],
            [*self.aliases[:-1], "registry.k8s.io/pause:3.9"],
        ):
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.query([_KUBEADM_ETCD_FALLBACK], output=output)

    def test_fallback_version_must_match_the_verified_etcd_asset(self):
        """The warning cannot select an etcd image different from the verified declaration."""
        assets = replace(self.assets, images=tuple(
            replace(image, alias=image.alias.replace("3.5.7-0", "3.5.6-0"))
            for image in self.assets.images
        ))
        with self.assertRaises(ValueError):
            self.query([_KUBEADM_ETCD_FALLBACK], assets=assets)

    def test_warning_requires_verified_assets(self):
        """The default query boundary cannot accept warning text without verified assets."""
        runner = Mock(spec=AnsibleRunner)
        runner.run_command.return_value = (self.aliases, [_KUBEADM_ETCD_FALLBACK])
        with self.assertRaises(ValueError):
            kubernetes_runtime._query(  # pylint: disable=protected-access
                runner, SimpleNamespace(vm_id=1, name="cloud1_runner", ip="192.0.2.1"),
                Path("/key"), Path("/known_hosts"), self.arguments,
            )

    def test_query_failure_reports_guest_command_and_actual_stderr(self):
        """Read-only CRI failures preserve actionable diagnostics instead of only sudo."""
        errors = [
            'time="2026-11-14T19:27:27+01:00" level=warning msg="runtime connect using default '
            "endpoints: [unix:///var/run/dockershim.sock unix:///run/containerd/containerd.sock "
            "unix:///run/crio/crio.sock unix:///var/run/cri-dockerd.sock]. As the default "
            'settings are now deprecated, you should set the endpoint instead."',
            "validate service connection: dial unix /var/run/dockershim.sock: no such file",
        ]
        with self.assertRaises(ValueError) as raised:
            self.query(errors, arguments=("sudo", "-n", "crictl", "info"), output=["{}"])
        diagnostic = str(raised.exception)
        self.assertIn("VM 1: verified Kubernetes command failed: sudo -n crictl info", diagnostic)
        self.assertIn("stderr:\n" + "\n".join(errors), diagnostic)

    def test_query_failure_bounds_stderr_but_retains_final_failure_marker(self):
        """Large stderr cannot hide the terminating timeout or nonzero process marker."""
        for marker in (
            "Command exited with non-zero return code 1: crictl info",
            "Command timed out after 30.000s: crictl info",
        ):
            with self.subTest(marker=marker), self.assertRaises(ValueError) as raised:
                self.query(
                    ["omitted early diagnostic", *("x" * 1000 for _ in range(30)), marker],
                    arguments=("sudo", "-n", "crictl", "info"),
                )
            diagnostic = str(raised.exception)
            self.assertIn(marker, diagnostic)
            self.assertNotIn("omitted early diagnostic", diagnostic)
            self.assertLess(len(diagnostic), 4300)


def python_proof(guest):
    """Build a trusted-caller receipt fixture without bootstrapping any guest."""
    identity = python_bootstrap.cache_identity()
    login = guest.name
    artifact = identity["continuum_guest_python_artifact_sha256"]
    prefix = f"/home/{login}/.continuum/python/{artifact}"
    return python_bootstrap.PythonInstallation(
        python_bootstrap.PythonTarget(guest.name, guest.ip, login), str(UUID(int=1)), 1001,
        prefix, prefix + "/python/bin/python3.12", prefix + "/ansible-python",
        identity["continuum_guest_python_wrapper_sha256"],
        identity["continuum_guest_python_wrapper_mode"], artifact,
        identity["continuum_guest_python_manifest_sha256"], (), "embedded",
    )


class ScopedSoftwareTests(unittest.TestCase):
    def test_unqualified_cri_profile_fails_before_any_guest_or_playbook(self):
        """The actual provider entry cannot turn caller pass text into guest authority."""
        from tests.unit.test_kubernetes_cri_profile import profile_fixture
        option, _manifest, _approved = profile_fixture(self.root)
        provider = self.experiment.software[0]
        provider = replace(provider, config={**provider.config, "cri_profile": option})
        self.experiment = replace(self.experiment, software=(provider, *self.experiment.software[1:]))
        with self.assertRaisesRegex(ValueError, "approved"):
            self.execute()
        self.assertEqual(self.inventories, [])
        self.runner.run_command.assert_not_called()

    def setUp(self):
        fixture = test_owned_plan.OwnedPlanTests()
        fixture.setUp()
        self.experiment = fixture._pinned_experiment()
        self.plan = build_plan(self.experiment)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key = self.root / "key"
        self.known_hosts = self.root / "known hosts"
        self.guests = tuple(
            GuestBinding(
                vm.vm_id, "local", "runner", f"{vm.tier}{vm.vm_id}_runner",
                str(UUID(int=vm.vm_id)), f"192.168.100.{vm.vm_id + 1}",
                self.root / "overlay", self.root / "seed",
            )
            for vm in self.experiment.infrastructure.resources
        )
        self.runner = Mock(spec=AnsibleRunner)
        self.python_installations = {
            guest.vm_id: python_proof(guest) for guest in self.guests
        }
        self.inventories = []
        self.authority = "127.0.0.1:5000"
        self.forwards = RegistryForwards(
            OwnedRegistry(self.authority, self.authority, "1" * 64, True, "2" * 32),
            self.guests,
            tuple(Mock(spec=["assert_live"]) for _guest in self.guests),
        )
        self.staged = tuple(
            StagedImage(
                image.local_name,
                f"{self.authority}/{image.local_name.split(':')[0]}@{image.source_manifest_digest}",
                ImageIdentity(
                    LeafManifest(image.source_manifest_digest,
                                 BlobDescriptor(image.expected_config_digest, 1, "config"), ()),
                    "linux/amd64",
                ),
                ((image.owner, image.role),),
            )
            for image in self.plan.image_declarations
        )
        self.images = {
            declaration.role: (
                f"{self.authority}/{image.local_name}", image.immutable_ref,
                image.identity.config_digest,
            )
            for declaration, image in zip(self.plan.image_declarations, self.staged)
        }
        self.flannel_source = flannel_fixture()

        def capture(playbook, inventory, aliases, known_hosts):
            self.assertEqual(inventory.stat().st_mode & 0o777, 0o600)
            self.inventories.append((playbook, json.loads(inventory.read_bytes()), aliases))
            ssh_options = scoped_ssh_options(known_hosts)
            self.assertIn("StrictHostKeyChecking=yes", ssh_options)
            self.assertIn(f'UserKnownHostsFile="{self.known_hosts}"', ssh_options)
            self.assertIn("GlobalKnownHostsFile=/dev/null", ssh_options)
            self.assertIn("UpdateHostKeys=no", ssh_options)

        self.runner.run_scoped_playbook.side_effect = capture
        self.runner.run_command.side_effect = self.command

    def command(self, argv, **_options):
        login, *args = argv[argv.index("--") + 1:]
        vm_id = next(guest.vm_id for guest in self.guests if login.endswith("@" + guest.ip))
        if args[:2] == ["kubeadm", "version"]:
            return ["v1.27.0"], []
        if args[:4] == ["kubeadm", "config", "images", "list"]:
            return [self.images[slot[0]][0] for slot in KUBE_IMAGE_SLOTS], []
        if args[:3] == ["sudo", "-n", "test"] or "pull" in args:
            return [], []
        pause = self.images["pause"][1]
        if args[-1] == "info":
            result = {"config": {"sandboxImage": pause, "registry": {
                "mirrors": {self.authority: {"endpoint": ["http://" + self.authority]}},
            }}}
        elif "inspecti" in args:
            image = next(image for image in self.images.values() if args[-1] in image[:2])
            result = {"status": {"id": image[2], "repoDigests": [image[1]]}}
        elif "nodes" in args:
            result = {"items": [
                node(guest.name.replace("_", ""), guest.ip) for guest in self.guests[:2]
            ]}
        elif args[0] == "kubectl" and "pods" in args:
            result = {"items": [row for row in self.pods() if "-n" not in args
                or row["metadata"]["namespace"] == args[args.index("-n") + 1]]}
        elif "crictl" in args and "pods" in args:
            hostname = self.guests[vm_id - 1].name.replace("_", "")
            result = {"items": [
                {"id": f"{index + 1:064x}", "metadata": pod["metadata"], "state": "SANDBOX_READY"}
                for index, pod in enumerate(self.pods()) if pod["spec"]["nodeName"] == hostname
                and ("--namespace" not in args or re.fullmatch(
                    args[args.index("--namespace") + 1], pod["metadata"]["namespace"]))
            ]}
        elif "inspectp" in args:
            result = {"status": {"id": args[-1]}, "info": {"image": self.images["pause"][0]}}
        else:
            raise AssertionError(f"unexpected guest command: {args}")
        return [json.dumps(result)], []

    def pods(self):
        pods = []
        for index, guest in enumerate(self.guests[:2]):
            name = guest.name.replace("_", "")
            for role in ("kube-proxy", "coredns", *(slot[0] for slot in KUBE_IMAGE_SLOTS
                                                   if slot[3] and index == 0)):
                pods.append(pod(name, "kube-system", f"{role}-{name}",
                                {"containers": {role: role}}, self.images))
            pods.append(pod(name, "kube-flannel", f"kube-flannel-ds-{name}",
                            FLANNEL_CONTAINERS, self.images, immutable=True))
        return pods

    def execute(self, plan=None, guests=None, python_installations=None, invocation_dir=None):
        if invocation_dir is None:
            invocation = tempfile.TemporaryDirectory()
            self.addCleanup(invocation.cleanup)
            invocation_dir = Path(invocation.name)
        self.invocation_dir = invocation_dir
        digest = hashlib.sha256(self.flannel_source).hexdigest()
        popen = subprocess.Popen

        def local_info(argv, **kwargs):
            arguments = shlex.split(argv[-1])
            self.assertEqual(arguments, ["sudo", "-n", "crictl", "info"])
            output, errors = self.runner.run_command([*argv[:-1], *arguments])
            program = "import os;os.write(1," + repr(("\n".join(output) + "\n").encode())
            program += ");os.write(2," + repr("\n".join(errors).encode()) + ")"
            return popen([sys.executable, "-I", "-B", "-c", program], **kwargs)

        with patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256", digest), \
                patch("modules.software.phase_execution.subprocess.Popen", side_effect=local_info):
            execute_software(
                self.experiment, self.plan if plan is None else plan,
                self.guests if guests is None else guests,
                self.runner, ssh_key=self.key, known_hosts=self.known_hosts,
                invocation_dir=invocation_dir, staged_images=self.staged, forwards=self.forwards,
                flannel_source=self.flannel_source,
                python_installations=(
                    self.python_installations if python_installations is None
                    else python_installations
                ),
            )

    def test_actual_after_action_retains_bad_native_info_before_validation(self):
        """The ordinary prepare hook preserves exact loaded config and command failures."""
        selection = self.experiment.software[0]
        owner = "software.module:" + selection.id
        actions = tuple(entry for entry in self.plan.phases[1].actions
                        if entry.owner.id == selection.id)
        targets = tuple((resource, guest) for resource in self.experiment.infrastructure.resources
                        for guest in self.guests if resource.vm_id == guest.vm_id
                        and resource.vm_id in selection.assigned_vm_ids)
        popen = subprocess.Popen
        for fault in ("mirror", "pause", "nonzero", "stderr"):
            with self.subTest(fault=fault):
                directory = self.root / fault
                directory.mkdir()
                payload = {"config": {"sandboxImage": self.images["pause"][1], "registry": {
                    "mirrors": {self.authority: {"endpoint": ["http://" + self.authority]}}}}}
                if fault == "mirror":
                    payload["config"]["registry"]["mirrors"] = {}
                if fault == "pause":
                    payload["config"]["sandboxImage"] = "registry.k8s.io/pause:3.9"
                raw = (json.dumps(payload, indent=2) + "\n").encode()
                error = b"native command diagnostic\n" if fault == "stderr" else b""
                status = 7 if fault == "nonzero" else 0
                context = SimpleNamespace(
                    selection=selection, actions=actions, targets=targets, runner=self.runner,
                    ssh_key=self.key, known_hosts=self.known_hosts, scratch=directory,
                    evidence_root=directory, staged_images=self.staged, forwards=self.forwards,
                    images=tuple(image for image in self.plan.image_declarations
                                 if image.owner == owner), flannel_source=self.flannel_source,
                )

                def legacy(arguments, native_output=raw.decode(),
                           native_error=error.decode(), **kwargs):
                    if arguments[-1] == "info":
                        return native_output.splitlines(), native_error.splitlines()
                    return self.command(arguments, **kwargs)

                def local_info(argv, native_output=raw, native_error=error,
                               native_status=status, **kwargs):
                    self.assertEqual(argv[-1], "sudo -n crictl info")
                    self.assertTrue(argv[-2].endswith("@" + targets[0][1].ip))
                    self.assertEqual(kwargs["env"], {})
                    program = "import os;os.write(1," + repr(native_output) + ");os.write(2,"
                    program += repr(native_error) + ");raise SystemExit(" + str(native_status) + ")"
                    return popen([sys.executable, "-I", "-B", "-c", program], **kwargs)

                self.runner.run_command.side_effect = legacy
                expected = "effective containerd config" if fault in ("mirror", "pause") \
                    else "query failed"
                with patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                           hashlib.sha256(self.flannel_source).hexdigest()), \
                        patch("modules.software.phase_execution.subprocess.Popen",
                              side_effect=local_info), self.assertRaisesRegex(ValueError, expected):
                    kubernetes_runtime.prepare(context).after_action(1)
                self.assertEqual((directory / "query-0.stdout").read_bytes(), raw)
                self.assertEqual((directory / "query-0.stderr").read_bytes(), error)
                receipt = json.loads((directory / "query-0.json").read_bytes())
                self.assertEqual(receipt["returncode"], status)
                self.assertEqual(receipt["captured_sha256"], [
                    hashlib.sha256(raw).hexdigest(), hashlib.sha256(error).hexdigest()])
                self.assertFalse(receipt["partial"])
                self.assertEqual(len(list(directory.glob("query-*.json"))), 1)

    def test_python_receipt_coverage_and_tamper_fail_before_any_module_command(self):
        proofs = dict(self.python_installations)
        proofs.pop(next(iter(proofs)))
        for invalid in (proofs, {**self.python_installations, 999: next(iter(proofs.values()))}, {
            vm_id: replace(proof, wrapper_mode=0o755)
            for vm_id, proof in self.python_installations.items()
        }):
            with self.subTest(size=len(invalid)), self.assertRaisesRegex(ValueError, "Python"):
                self.execute(python_installations=invalid)
        self.runner.run_command.assert_not_called()
        self.runner.run_scoped_playbook.assert_not_called()

    def test_no_software_actions_require_an_empty_python_receipt_collection(self):
        self.experiment = replace(self.experiment, software=())
        self.plan = replace(self.plan, phases=tuple(
            replace(phase, actions=(), images=()) if phase.phase == "software" else phase
            for phase in self.plan.phases
        ))
        self.execute(python_installations={})
        with self.assertRaisesRegex(ValueError, "exact software action"):
            self.execute()
        self.runner.run_command.assert_not_called()
        self.runner.run_scoped_playbook.assert_not_called()

    def test_exact_scoped_inventories_and_controller_readiness(self):
        self.execute()
        registry, kube, endpoints = self.inventories
        self.assertTrue(registry[0].endswith("/k8s_registry.yml"))
        self.assertEqual(registry[2], ("vm_1", "vm_2"))
        self.assertEqual(kube[2], ("vm_1", "vm_2"))
        self.assertEqual(endpoints[2], ("vm_3", "vm_4"))
        for _playbook, inventory, _aliases in self.inventories:
            for group in inventory["all"]["children"].values():
                for alias, fields in group.get("hosts", {}).items():
                    self.assertEqual(fields["ansible_python_interpreter"],
                                     self.python_installations[int(alias[3:])].ansible_interpreter)
        self.assertEqual(list(kube[1]["all"]["children"]["cloudcontroller"]["hosts"]), ["vm_1"])
        self.assertEqual(list(kube[1]["all"]["children"]["clouds"]["hosts"]), ["vm_2"])
        self.assertEqual(list(endpoints[1]["all"]["children"]["endpoints"]["hosts"]),
                         ["vm_3", "vm_4"])
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(
            kube[1]["all"]["vars"]["rm_k8s_control_plane_image_repository"], self.authority
        )
        self.assertIn("inspecti", self.runner.run_command.call_args.args[0])
        self.assertIn("-F", self.runner.run_command.call_args.args[0])

    def test_bad_later_action_is_rejected_before_first_ansible_call(self):
        software = self.plan.phases[1]
        endpoint = software.actions[-1]
        for changes in ({"vm_ids": (1,)}, {"extra_vars": {"ansible_host": "other"}}):
            with self.subTest(changes=changes):
                tampered = replace(endpoint, action=replace(endpoint.action, **changes))
                phase = replace(software, actions=(*software.actions[:-1], tampered))
                plan = replace(self.plan, phases=(self.plan.phases[0], phase, self.plan.phases[2]))
                with self.assertRaises(ValueError):
                    self.execute(plan=plan)
                self.runner.run_scoped_playbook.assert_not_called()

    def test_duplicate_admitted_guest_identity_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.execute(guests=(self.guests[0], *self.guests))
        self.runner.run_scoped_playbook.assert_not_called()

    def test_missing_forward_or_changed_staged_identity_fails_before_remote_dispatch(self):
        forwards = self.forwards
        staged = self.staged
        for missing in (True, False):
            with self.subTest(missing_forward=missing):
                self.forwards = replace(forwards, guests=forwards.guests[1:]) if missing else forwards
                self.staged = staged if missing else (
                    replace(staged[0], immutable_ref=staged[1].immutable_ref), *staged[1:]
                )
                with self.assertRaises(ValueError):
                    self.execute()
                self.runner.run_command.assert_not_called()
                self.runner.run_scoped_playbook.assert_not_called()

    def test_wrong_kubeadm_aliases_or_existing_admin_config_prevent_guest_mutation(self):
        for stale in (True, False):
            def rejected(argv, **kwargs):
                if stale and "/etc/kubernetes/admin.conf" in argv:
                    return [], ["admin.conf exists"]
                if not stale and "images" in argv:
                    return ["registry.k8s.io/pause:3.9"], []
                return self.command(argv, **kwargs)

            with self.subTest(stale_admin_conf=stale):
                self.runner.run_command.side_effect = rejected
                with self.assertRaises(ValueError):
                    self.execute()
                self.runner.run_scoped_playbook.assert_not_called()

    def test_pinned_kubeadm_etcd_fallback_warning_keeps_verified_image_admission(self):
        """Stock kubeadm emits its known etcd fallback warning on a successful image list."""
        def warned(argv, **kwargs):
            output, errors = self.command(argv, **kwargs)
            if "images" in argv:
                return output, [_KUBEADM_ETCD_FALLBACK]
            return output, errors

        self.runner.run_command.side_effect = warned
        self.execute()
        self.assertEqual(self.runner.run_scoped_playbook.call_count, 3)

    def test_native_cri_sandbox_inspection_verifies_tagged_and_immutable_pause_images(self):
        """CRI inspection follows the actual pause reference to its verified image identity."""
        for actual_ref in self.images["pause"][:2]:
            def inspected(argv, actual_ref=actual_ref, **kwargs):
                if "ctr" in argv:
                    return [], ["DEPRECATION: containerd registry mirrors/configs"]
                if "inspectp" in argv:
                    return [json.dumps({"status": {"id": argv[-1]},
                                        "info": {"image": actual_ref}})], []
                return self.command(argv, **kwargs)

            self.runner.run_scoped_playbook.reset_mock()
            self.runner.run_command.side_effect = inspected
            with self.subTest(actual_ref=actual_ref):
                with patch("modules.software.kubernetes.runtime.time.sleep"):
                    self.execute()
                self.assertEqual(self.runner.run_scoped_playbook.call_count, 3)

    def test_cri_sandbox_identity_and_resolved_pause_image_are_both_required(self):
        """A correct pause tag cannot hide a different sandbox, manifest or image config."""
        for fault in ("sandbox", "reference", "manifest", "config"):
            inspected = []

            def rejected(argv, fault=fault, inspected=inspected, **kwargs):
                output, errors = self.command(argv, **kwargs)
                if "inspectp" in argv:
                    inspected.append(argv[-1])
                    payload = json.loads(output[0])
                    if fault == "sandbox":
                        payload["status"]["id"] = "f" * 64
                    if fault == "reference":
                        payload["info"]["image"] = "registry.k8s.io/pause:3.9"
                    return [json.dumps(payload)], errors
                if inspected and "inspecti" in argv:
                    payload = json.loads(output[0])
                    if fault == "manifest":
                        payload["status"]["repoDigests"] = []
                    if fault == "config":
                        payload["status"]["id"] = "sha256:" + "f" * 64
                    return [json.dumps(payload)], errors
                return output, errors

            self.runner.run_scoped_playbook.reset_mock()
            self.runner.run_command.side_effect = rejected
            with self.subTest(fault=fault), patch("modules.software.kubernetes.runtime.time.sleep"):
                with self.assertRaisesRegex(ValueError, "sandbox|CRI image"):
                    self.execute()
                self.assertEqual(self.runner.run_scoped_playbook.call_count, 2)

    def test_wrong_live_pod_image_or_pause_sandbox_prevents_endpoint_dispatch(self):
        for bad_sandbox in (True, False):
            self.runner.run_scoped_playbook.reset_mock()

            def rejected(argv, **kwargs):
                if bad_sandbox and "inspectp" in argv:
                    return [json.dumps({"status": {"id": argv[-1]},
                                        "info": {"image": "registry.k8s.io/pause:3.9"}})], []
                if not bad_sandbox and "kubectl" in argv and "pods" in argv:
                    output, errors = self.command(argv, **kwargs)
                    pods = json.loads(output[0])["items"]
                    pods[0]["status"]["containerStatuses"][0]["imageID"] = "unexpected"
                    return [json.dumps({"items": pods})], errors
                return self.command(argv, **kwargs)

            with self.subTest(bad_sandbox=bad_sandbox):
                self.runner.run_command.side_effect = rejected
                with patch("modules.software.kubernetes.runtime.time.sleep"):
                    with self.assertRaises(ValueError):
                        self.execute()
                self.assertEqual(self.runner.run_scoped_playbook.call_count, 2)

    def test_other_software_pods_and_sandboxes_do_not_enter_kubernetes_provider_scope(self):
        """A complete Kubernetes provider coexists with independently verified Knative resources."""
        pods = self.pods()
        pods.append({"metadata": {"namespace": "knative-serving", "name": "activator-abc"},
            "status": {"phase": "Running"},
            "spec": {"nodeName": self.guests[0].name.replace("_", "")}})
        with patch.object(self, "pods", return_value=pods):
            self.execute()
        pod_queries = [call.args[0] for call in self.runner.run_command.call_args_list
                       if "kubectl" in call.args[0] and "pods" in call.args[0]]
        self.assertEqual({argv[argv.index("-n") + 1] for argv in pod_queries},
                         {"kube-system", "kube-flannel"})
        cri_queries = [call.args[0] for call in self.runner.run_command.call_args_list
                       if "crictl" in call.args[0] and "pods" in call.args[0]]
        self.assertTrue(cri_queries)
        self.assertEqual({argv[argv.index("--namespace") + 1] for argv in cri_queries},
                         {"^kube-system$", "^kube-flannel$"})

    def test_unexpected_active_pod_or_ready_sandbox_prevents_endpoint_dispatch(self):
        for unexpected_pod in (True, False):
            self.runner.run_scoped_playbook.reset_mock()

            def rejected(argv, **kwargs):
                output, errors = self.command(argv, **kwargs)
                metadata = {"namespace": "kube-system", "name": "unplanned"}
                if unexpected_pod and "kubectl" in argv and "pods" in argv:
                    payload = json.loads(output[0])
                    payload["items"].append({
                        "metadata": metadata, "status": {"phase": "Running"},
                        "spec": {"containers": [{"image": "docker.io/public/unplanned:latest"}]},
                    })
                    output = [json.dumps(payload)]
                if not unexpected_pod and "crictl" in argv and "pods" in argv:
                    payload = json.loads(output[0])
                    payload["items"].append({
                        "id": "f" * 64, "metadata": metadata, "state": "SANDBOX_READY",
                    })
                    output = [json.dumps(payload)]
                return output, errors

            with self.subTest(unexpected_pod=unexpected_pod):
                self.runner.run_command.side_effect = rejected
                with patch("modules.software.kubernetes.runtime.time.sleep"):
                    with self.assertRaisesRegex(ValueError, "unexpected active|unexpected READY"):
                        self.execute()
                self.assertEqual(self.runner.run_scoped_playbook.call_count, 2)

    def test_stock_images_cannot_be_moved_to_another_phase(self):
        infrastructure, software, benchmark = self.plan.phases
        moved = replace(self.plan, phases=(
            infrastructure, replace(software, images=()),
            replace(benchmark, images=benchmark.images + software.images),
        ))
        with self.assertRaisesRegex(ValueError, "planned stock and Flannel"):
            self.execute(plan=moved)
        self.runner.run_scoped_playbook.assert_not_called()

    def test_missing_coredns_replica_prevents_endpoint_dispatch(self):
        def incomplete(argv, **kwargs):
            output, errors = self.command(argv, **kwargs)
            if ("kubectl" in argv and "pods" in argv
                and argv[argv.index("-n") + 1] == "kube-system"):
                pods = json.loads(output[0])["items"]
                pods.remove(next(row for row in pods if row["metadata"]["name"].startswith("coredns-")))
                return [json.dumps({"items": pods})], errors
            return output, errors

        self.runner.run_command.side_effect = incomplete
        with patch("modules.software.kubernetes.runtime.time.sleep"):
            with self.assertRaisesRegex(ValueError, "CoreDNS"):
                self.execute()
        self.assertEqual(self.runner.run_scoped_playbook.call_count, 2)

    def test_missing_selected_module_is_rejected_before_execution(self):
        software = replace(self.plan.phases[1], actions=self.plan.phases[1].actions[:1])
        plan = replace(self.plan, phases=(self.plan.phases[0], software, self.plan.phases[2]))
        with self.assertRaisesRegex(ValueError, "every selected module"):
            self.execute(plan=plan)
        self.runner.run_scoped_playbook.assert_not_called()

    def test_failed_play_removes_only_its_local_join_artifacts(self):
        unrelated = self.root / "preserve"
        unrelated.write_text("other invocation", encoding="utf-8")

        def failed(_playbook, inventory, _aliases, _known_hosts):
            (inventory.parent / "join-command.txt").write_text("private", encoding="utf-8")
            raise RuntimeError("Ansible failed")

        self.runner.run_scoped_playbook.side_effect = failed
        with self.assertRaisesRegex(RuntimeError, "Ansible failed"):
            self.execute()
        self.assertEqual(list(self.root.iterdir()), [unrelated])
        self.runner.run_scoped_playbook.assert_called_once()

    def test_readiness_retries_only_bounded_ssh_commands_and_fails(self):
        def readiness_timeout(argv, **kwargs):
            if "nodes" in argv:
                return [], ["Command timed out after 30.000s"]
            return self.command(argv, **kwargs)

        self.runner.run_command.side_effect = readiness_timeout
        with patch("resource_manager.kubernetes.kubernetes.time.sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "did not become Ready"):
                self.execute()
        attempts = [call for call in self.runner.run_command.call_args_list
                    if "nodes" in call.args[0]]
        self.assertEqual(len(attempts), 5)
        self.assertEqual(sleep.call_count, 4)
        for call in attempts:
            self.assertEqual(call.kwargs, {"check": False, "timeout_seconds": 30})
        self.assertEqual(self.runner.run_scoped_playbook.call_count, 2)


class ScopedAnsibleCommandTests(unittest.TestCase):
    def test_optional_deadline_terminates_a_real_local_command(self):
        runner = object.__new__(AnsibleRunner)
        runner.config = {}
        runner.default_env = {}
        runner._executor = Machine("local", True)
        command = [sys.executable, "-c", "import time; time.sleep(3)"]
        _, errors = runner.run_command(command, check=False, timeout_seconds=0.05)
        self.assertTrue(any("Command timed out" in line for line in errors))

    def test_scoped_output_check_defaults_strict_and_can_be_deferred(self):
        """Deferring output checks preserves vectors and exact host scope validation."""
        runner = object.__new__(AnsibleRunner)
        runner.ansible_playbook_bin = 'ansible-playbook'
        runner.repo_root = str(Path(__file__).resolve().parents[2])
        runner.config = {}
        runner.default_env = {}
        runner._executor = Mock()
        vectors = ([f'full stdout {index}\n' for index in range(130)], ['ERROR! failure\n'])
        runner._executor.process.return_value = [vectors]
        arguments = ('playbooks/resource_manager/endpoint_install.yml',
                     Path('/tmp/private/inventory.json'), ('vm_1',),
                     Path('/tmp/private/known_hosts'))
        with self.assertLogs(level='ERROR'), self.assertRaises(SystemExit):
            runner.run_scoped_playbook(*arguments)
        result = runner.run_scoped_playbook(*arguments, check=False)
        self.assertIs(result, vectors)
        with self.assertRaisesRegex(ValueError, 'canonical host aliases'):
            runner.run_scoped_playbook(*arguments[:2], ('all',), arguments[3], check=False)

    def test_scoped_argv_limits_hosts_and_filters_inherited_ansible_environment(self):
        runner = object.__new__(AnsibleRunner)
        runner.ansible_playbook_bin = "ansible-playbook"
        runner.repo_root = str(Path(__file__).resolve().parents[2])
        runner.config = {}
        runner.default_env = {"ANSIBLE_CONFIG": str(Path(runner.repo_root) / "ansible.cfg")}
        runner._executor = Mock()
        runner._executor.process.return_value = [(["PLAY RECAP", "vm_1 : ok=1 failed=0"], [])]
        inventory = Path("/tmp/private/inventory.json")
        with patch.dict("os.environ", {"ANSIBLE_SSH_ARGS": "unsafe", "ANSIBLE_INVENTORY": "bad"}):
            runner.run_scoped_playbook(
                "playbooks/resource_manager/endpoint_install.yml", inventory, ("vm_1",),
                Path("/tmp/private/known_hosts"),
            )
        _, argv = runner._executor.process.call_args.args
        env = runner._executor.process.call_args.kwargs["env"]
        self.assertEqual(argv[1:5], ["-i", str(inventory), "--limit", "vm_1"])
        self.assertEqual(env["ANSIBLE_HOST_KEY_CHECKING"], "True")
        self.assertNotIn("ANSIBLE_INVENTORY", env)
        self.assertNotIn("unsafe", env["ANSIBLE_SSH_ARGS"])


def node(name, ip, ready="True"):
    return {
        "metadata": {"name": name},
        "status": {
            "addresses": [{"type": "InternalIP", "address": ip}],
            "conditions": [{"type": "Ready", "status": ready}],
        },
    }


def flannel_fixture():
    images = {role: tag for role, tag, _leaf, _config in FLANNEL_PINS}
    return yaml.safe_dump({
        "kind": "DaemonSet",
        "metadata": {"name": "kube-flannel-ds", "namespace": "kube-flannel"},
        "spec": {"template": {"spec": {
            section: [{"name": name, "image": images[role]} for name, role in roles.items()]
            for section, roles in FLANNEL_CONTAINERS.items()
        }}},
    }).encode()


def pod(node_name, namespace, name, containers, images, *, immutable=False):
    result = {
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"nodeName": node_name}, "status": {"phase": "Running"},
    }
    for section, roles in containers.items():
        result["spec"][section] = [
            {"name": container, "image": images[role][int(immutable)]}
            for container, role in roles.items()
        ]
        statuses = "initContainerStatuses" if section == "initContainers" else "containerStatuses"
        result["status"][statuses] = [
            {"name": container, "imageID": images[role][1], "ready": True,
             "state": {"terminated": {"exitCode": 0}}}
            for container, role in roles.items()
        ]
    return result


class ScopedReadinessTests(unittest.TestCase):
    def test_requires_exact_unique_ready_nodes_and_internal_ips(self):
        expected = {"cloud1": "192.168.100.2", "cloud2": "192.168.100.3"}
        first = node("cloud1", expected["cloud1"])
        second = node("cloud2", expected["cloud2"])
        check_scoped_nodes({"items": [second, first]}, expected)
        for rows in (
            [first], [first, first], [first, second, node("extra", "192.168.100.4")],
            [first, node("cloud2", "192.168.100.4")],
            [first, node("cloud2", expected["cloud2"], "False")],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                check_scoped_nodes({"items": rows}, expected)


class RetainedQueryTests(unittest.TestCase):
    def setUp(self):
        fixture = ScopedSoftwareTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.guest = fixture.guests[0]
        self.worker = fixture.guests[1]
        self.context = SimpleNamespace(
            targets=((fixture.experiment.infrastructure.resources[0], self.guest),),
            known_hosts=fixture.known_hosts, ssh_key=fixture.key, evidence_root=fixture.root,
        )
        self.popen = subprocess.Popen

    def query(self, program, *, timeout=2, guest=None, stderr_policy=None):
        captured = []

        def local_child(argv, **kwargs):
            captured.append(argv)
            self.assertEqual(kwargs["env"], {})
            return self.popen([sys.executable, "-I", "-B", "-c", program], **kwargs)

        with patch("modules.software.phase_execution.subprocess.Popen", side_effect=local_child):
            options = {} if stderr_policy is None else {'stderr_policy': stderr_policy}
            result = retained_query(self.context, guest or self.guest,
                                    ("fixed-read", "a b"), timeout=timeout, **options)
        self.assertEqual(captured[0][0], "/usr/bin/ssh")
        self.assertEqual(captured[0][-1], "fixed-read 'a b'")
        self.assertIn("StrictHostKeyChecking=yes", captured[0])
        self.assertTrue(captured[0][-2].endswith("@" + (guest or self.guest).ip))
        return result

    def receipt(self):
        return json.loads((self.context.evidence_root / "query-0.json").read_bytes())

    def test_exact_scope_and_success_capture(self):
        with patch("modules.software.phase_execution.subprocess.Popen") as popen:
            with self.assertRaisesRegex(ValueError, "assignment"):
                retained_query(self.context, replace(self.guest, ip="192.0.2.9"), ("fixed",))
            popen.assert_not_called()
        self.assertEqual(self.query("print('bounded result')"), ["bounded result"])
        self.assertFalse(self.receipt()["partial"])
        self.assertEqual(self.receipt()["returncode"], 0)

    def test_assigned_worker_read_does_not_expand_controller_action_targets(self):
        """An add-on can authenticate its worker evidence through actual core bindings."""
        original = self.context.targets
        self.context.assigned_guests = (self.guest, self.worker)
        self.assertEqual(self.query("print('worker evidence')", guest=self.worker),
                         ["worker evidence"])
        self.assertEqual(self.context.targets, original)

    def test_assigned_read_scope_rejects_changed_binding_and_foreign_vm(self):
        """A matching ID alone cannot authorize another address or undeclared guest."""
        self.context.assigned_guests = (self.guest, self.worker)
        for guest in (replace(self.worker, ip="192.0.2.99"), replace(self.worker, vm_id=99)):
            with self.subTest(guest=guest), \
                    patch("modules.software.phase_execution.subprocess.Popen") as popen:
                with self.assertRaisesRegex(ValueError, "assignment"):
                    retained_query(self.context, guest, ("fixed-read",))
                popen.assert_not_called()

    def test_nonzero_and_stderr_are_preserved_before_rejection(self):
        with self.assertRaisesRegex(ValueError, "query failed"):
            self.query("import sys; print('prefix'); print('diagnostic',file=sys.stderr); sys.exit(7)")
        self.assertEqual(self.receipt()["returncode"], 7)
        self.assertEqual((self.context.evidence_root / "query-0.stdout").read_bytes(), b"prefix\n")
        self.assertEqual((self.context.evidence_root / "query-0.stderr").read_bytes(), b"diagnostic\n")

    def test_trusted_stderr_policy_requires_real_zero_exit_and_preserves_raw_streams(self):
        """The explicit module policy cannot override exit status or stock strictness."""
        raw = (b'I1116 23:50:34.594472    8318 kubectl.go:32] '
               b'%!s(int64=1794869434594450218) [CONTINUUM] 0400\n'
               b'I1116 23:50:34.643012    8318 kubectl.go:38] '
               b'%!s(int64=1794869434642997569) [CONTINUUM] 0402\n')
        runner = Mock(spec=AnsibleRunner)
        runner.run_command.return_value = (['{}'], raw.decode().splitlines())
        with self.assertRaisesRegex(ValueError, 'verified Kubernetes command failed'):
            kubernetes_runtime._query(  # pylint: disable=protected-access
                runner, self.guest, self.context.ssh_key, self.context.known_hosts,
                ('kubectl', 'get', 'pods', '-o', 'json'),
            )
        program = "import os;print('payload');os.write(2," + repr(raw) + ')'
        with self.assertRaisesRegex(ValueError, 'query failed'):
            self.query(program)
        self.assertEqual(self.query(program, stderr_policy=accept_kubectl_trace_stderr),
                         ['payload'])
        self.assertEqual((self.context.evidence_root / 'query-1.stderr').read_bytes(), raw)
        self.assertEqual(json.loads((self.context.evidence_root / 'query-1.json').read_bytes())[
            'returncode'], 0)
        with self.assertRaisesRegex(ValueError, 'query failed'):
            self.query(program + ";raise SystemExit(7)",
                       stderr_policy=lambda _raw: self.fail('nonzero must not call the policy'))
        self.assertEqual(json.loads((self.context.evidence_root / 'query-2.json').read_bytes())[
            'returncode'], 7)
        with self.assertRaisesRegex(ValueError, 'query failed'):
            self.query(program + ";os.write(2,b'Error from server: forbidden\\n')",
                       stderr_policy=accept_kubectl_trace_stderr)
        self.assertEqual((self.context.evidence_root / 'query-3.stderr').read_bytes(),
                         raw + b'Error from server: forbidden\n')

    def test_finite_pull_budget_captures_actual_success(self):
        """A slow native image pull may use 120 seconds without losing its actual status."""
        self.assertEqual(self.query("print('pulled')", timeout=120), ["pulled"])
        self.assertEqual(self.receipt()["returncode"], 0)

    def test_finite_pull_budget_preserves_actual_failure(self):
        """The extended budget preserves native failure streams before raising."""
        with self.assertRaisesRegex(ValueError, "query failed"):
            self.query("import sys; print('pull failed',file=sys.stderr); sys.exit(23)", timeout=120)
        self.assertEqual(self.receipt()["returncode"], 23)
        self.assertEqual((self.context.evidence_root / "query-0.stderr").read_bytes(), b"pull failed\n")

    def test_invalid_pull_budgets_fail_before_transport(self):
        """The larger selected pull budget remains finite and strictly bounded."""
        for budget in (0, -1, 121):
            with self.subTest(budget=budget), \
                    patch("modules.software.phase_execution.subprocess.Popen") as popen:
                with self.assertRaisesRegex(ValueError, "budget"):
                    retained_query(self.context, self.guest, ("fixed",), timeout=budget)
                popen.assert_not_called()

    def test_cap_keeps_bounded_raw_prefix_and_owned_child_status(self):
        with self.assertRaisesRegex(ValueError, "output exceeded"):
            self.query("import os; os.write(1,b'x'*(3*1024*1024))")
        self.assertTrue(self.receipt()["partial"])
        self.assertEqual((self.context.evidence_root / "query-0.stdout").stat().st_size, 2*1024*1024)
        self.assertIsNotNone(self.receipt()["returncode"])

    def test_timeout_preserves_output_and_exact_primary_if_receipt_fails(self):
        with self.assertRaises(TimeoutError):
            self.query("import time; print('prefix',flush=True); time.sleep(2)", timeout=.2)
        self.assertEqual(self.receipt()["failure"], "TimeoutError")
        self.assertEqual((self.context.evidence_root / "query-0.stdout").read_bytes(), b"prefix\n")
        primary = KeyboardInterrupt("exact primary")
        with patch("modules.software.phase_execution.subprocess.Popen", side_effect=primary), \
                patch("modules.software.phase_execution.write_private_receipt", side_effect=OSError("disk")):
            with self.assertRaises(KeyboardInterrupt) as failure:
                retained_query(self.context, self.guest, ("fixed",))
        self.assertIs(failure.exception, primary)
        self.assertIn("evidence failed", getattr(primary, "__notes__")[0])


class RetainedOwnerInputTests(unittest.TestCase):
    def test_shared_stock_assets_keep_original_cohort_in_retained_mapping(self):
        fixture = ScopedSoftwareTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        module, = (s for s in fixture.experiment.software if s.descriptor.name == "kubernetes")
        resources = {resource.vm_id: resource for resource in fixture.experiment.infrastructure.resources}
        targets = tuple((resources[guest.vm_id], guest) for guest in fixture.guests
                        if guest.vm_id in module.assigned_vm_ids)
        phase, = (phase for phase in fixture.plan.phases if phase.phase == "software")
        registry = SharedRegistry(fixture.authority, "continuum/stock", phase.images)
        declarations = {item.local_name: item for item in phase.images}
        staged = tuple(replace(image, immutable_ref=registry.loopback + "/"
            + registry.destination(declarations[image.local_name]).partition(":")[0]
            + "@" + image.identity.manifest_digest) for image in fixture.staged
            if image.local_name in declarations)
        batch = PreparedImageBatch(phase.images, "reuse", {
            (row.source_ref, row.platform, row.expected_config_digest):
            next(image.identity for image in staged if image.local_name == row.local_name)
            for row in phase.images})
        forwards = RegistryForwards(registry, fixture.guests, (Mock(spec=["assert_live"]),))
        with patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                   hashlib.sha256(fixture.flannel_source).hexdigest()):
            fresh = prepare_kubernetes_assets(module, targets, phase.images, staged,
                                               forwards, fixture.flannel_source)
            retained = retained_kubernetes_assets(module, targets, phase.images, batch,
                registry.loopback, fixture.flannel_source, namespace=registry.namespace)
            self.assertEqual(fresh, retained)
            self.assertEqual(fresh.authority, registry.loopback)
            self.assertEqual(fresh.software_repository, registry.software_repository)
            self.assertTrue(all(alias.startswith(registry.software_repository + "/")
                                for alias in fresh.kubeadm_aliases))
            with self.assertRaises(ValueError):
                prepare_kubernetes_assets(module, targets, phase.images, fixture.staged,
                                            forwards, fixture.flannel_source)

    def test_metadata_assets_bind_exact_sources_targets_and_authority_without_forwards(self):
        fixture = ScopedSoftwareTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        module, = (s for s in fixture.experiment.software if s.descriptor.name == "kubernetes")
        resources = {r.vm_id: r for r in fixture.experiment.infrastructure.resources}
        targets = tuple((resources[g.vm_id], g) for g in fixture.guests
                        if g.vm_id in module.assigned_vm_ids)
        phase, = (p for p in fixture.plan.phases if p.phase == "software")
        staged = {s.local_name: s for s in fixture.staged}
        batch = PreparedImageBatch(phase.images, "reuse", {
            (d.source_ref, d.platform, d.expected_config_digest): staged[d.local_name].identity
            for d in phase.images
        })
        with patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                   hashlib.sha256(fixture.flannel_source).hexdigest()):
            assets = retained_kubernetes_assets(module, targets, phase.images, batch,
                                               fixture.authority, fixture.flannel_source)
            self.assertEqual(len(assets.images), 9)
            for image in assets.images:
                self.assertIn(image.immutable_ref, {s.immutable_ref for s in fixture.staged})
            for authority in ("public.example:5000", "127.0.0.1:80"):
                with self.subTest(authority=authority), self.assertRaises(ValueError):
                    retained_kubernetes_assets(module, targets, phase.images, batch,
                                               authority, fixture.flannel_source)
            with self.assertRaises(ValueError):
                retained_kubernetes_assets(module, targets, phase.images,
                    replace(batch, sources={}), fixture.authority, fixture.flannel_source)
            changed = (replace(phase.images[0], target_vm_ids=(999,)), *phase.images[1:])
            with self.assertRaises(ValueError):
                retained_kubernetes_assets(module, targets, changed,
                    replace(batch, declarations=changed), fixture.authority, fixture.flannel_source)

    def test_endpoint_actual_program_uses_fixed_socket_and_removes_private_config(self):
        from modules.software.endpoint_runtime.runtime import _DOCKER_INFO
        paths = []

        def fake_docker(argv, **kwargs):
            self.assertEqual(argv[:2], ["/usr/bin/docker", "--host=unix:///var/run/docker.sock"])
            private = Path(argv[3])
            paths.append(private)
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)
            self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin", "HOME": str(private),
                                            "DOCKER_CONFIG": str(private)})
            self.assertEqual(kwargs["timeout"], 15)
            return SimpleNamespace(returncode=0)

        with patch("subprocess.run", side_effect=fake_docker):
            with self.assertRaises(SystemExit) as completed:
                exec(compile(_DOCKER_INFO, "<retained-endpoint-proof>", "exec"), {})
        self.assertEqual(completed.exception.code, 0)
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())


class ScopedJoinRoleTests(unittest.TestCase):
    def test_join_secrets_use_private_paths_and_only_an_explicit_local_delegate(self):
        root = Path(__file__).resolve().parents[2] / "roles/resource_manager"
        controller, worker = [
            next(task for task in yaml.safe_load((root / role / "tasks/main.yml").read_bytes())
                 if task.get("no_log") is True)
            for role in ("k8s_control_plane", "k8s_worker_join")
        ]
        local = controller["block"][1]
        self.assertEqual(local["delegate_to"], "localhost")
        self.assertIs(local["become"], False)
        self.assertEqual(local["ansible.builtin.copy"]["mode"], "0600")
        self.assertEqual(worker["block"][0]["ansible.builtin.copy"]["mode"], "0600")
        cleanup = worker["always"][0]["ansible.builtin.file"]
        self.assertEqual(cleanup, {"path": "{{ continuum_scoped_join_file }}", "state": "absent"})


class KubernetesRuntimeAssetTests(unittest.TestCase):
    def test_rewrite_hash_bound_flannel_with_only_exact_named_image_replacements(self):
        source = flannel_fixture()
        refs = {
            "flannel": "127.0.0.1:5000/flannel@sha256:" + "1" * 64,
            "flannel-cni-plugin": "127.0.0.1:5000/flannel-cni-plugin@sha256:" + "2" * 64,
        }
        with patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                   hashlib.sha256(source).hexdigest()):
            rendered = render_flannel(source, refs)
            self.assertEqual(rendered.count(refs["flannel"]), 2)
            self.assertEqual(rendered.count(refs["flannel-cni-plugin"]), 1)
            self.assertNotIn("ghcr.io", rendered)
            with self.assertRaisesRegex(ValueError, "checksum"):
                render_flannel(source + b" ", refs)

    def test_rejects_wrong_kubeadm_aliases_and_containerd_runtime_config(self):
        authority = "127.0.0.1:5000"
        aliases = (authority + "/pause:3.9", authority + "/etcd:3.5.7-0")
        check_kubeadm_aliases(list(reversed(aliases)), aliases)
        with self.assertRaisesRegex(ValueError, "kubeadm aliases"):
            check_kubeadm_aliases([aliases[0], "registry.k8s.io/etcd:3.5.7-0"], aliases)
        pause = authority + "/pause@sha256:" + "1" * 64
        config = {"config": {"sandboxImage": pause, "registry": {
            "mirrors": {authority: {"endpoint": ["http://" + authority]}},
        }}}
        check_containerd_config(config, authority, pause)
        config["config"]["registry"]["mirrors"][authority]["endpoint"].append("https://public")
        with self.assertRaisesRegex(ValueError, "containerd"):
            check_containerd_config(config, authority, pause)

    def test_cri_identity_and_sandbox_ref_are_separately_verified(self):
        reference = "127.0.0.1:5000/pause@sha256:" + "1" * 64
        config = "sha256:" + "2" * 64
        check_cri_image({"status": {"id": config, "repoDigests": [reference]}}, reference, config)
        with self.assertRaisesRegex(ValueError, "CRI image"):
            check_cri_image({"status": {"id": config, "repoDigests": []}}, reference, config)
        sandbox_id = "a" * 64
        alias = "127.0.0.1:5000/pause:3.9"
        for actual in (reference, alias):
            self.assertEqual(check_pause_container(
                {"status": {"id": sandbox_id}, "info": {"image": actual}},
                sandbox_id, reference, alias,
            ), actual)
        for payload in (
            {"status": {"id": "b" * 64}, "info": {"image": alias}},
            {"status": {"id": sandbox_id}, "info": {"image": "registry.k8s.io/pause:3.9"}},
            {"status": {"id": sandbox_id}, "info": {}},
            None,
        ):
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "sandbox"):
                check_pause_container(payload, sandbox_id, reference, alias)
