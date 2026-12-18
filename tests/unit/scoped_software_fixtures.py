"""Scoped guest, registry and Kubernetes fixtures for offline software tests."""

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
from infrastructure.oci_image_identity import BlobDescriptor, ImageIdentity, LeafManifest
from infrastructure.pinned_image_registry import OwnedRegistry, StagedImage
from infrastructure.registry_forwarding import RegistryForwards
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.infrastructure.qemu import python_bootstrap
from modules.runtime_dispatch import SoftwareContext
from modules.software.phase_execution import execute_software
from modules.software.kubernetes.runtime_assets import (
    FLANNEL_CONTAINERS,
    FLANNEL_PINS,
    KUBE_IMAGE_SLOTS,
)
from resource_manager.owned_plan import build_plan
from tests.unit.workload_fixtures import pinned_classification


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


def node(name, ip, ready="True"):
    """Return a single kubelet node observation."""
    return {
        "metadata": {"name": name},
        "status": {
            "addresses": [{"type": "InternalIP", "address": ip}],
            "conditions": [{"type": "Ready", "status": ready}],
        },
    }


def flannel_fixture():
    """Use the declared Flannel images in a minimal DaemonSet."""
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
    """Return a running Pod and its resolved image identities."""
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


def staged_images(images, authority):
    """Bind the plan's pinned manifests and configs to an inert registry."""
    return tuple(
        StagedImage(
            image.local_name,
            f"{authority}/{image.local_name.split(':')[0]}@{image.source_manifest_digest}",
            ImageIdentity(
                LeafManifest(image.source_manifest_digest,
                             BlobDescriptor(image.expected_config_digest, 1, "config"), ()),
                "linux/amd64",
            ),
            ((image.owner, image.role),),
        )
        for image in images
    )


def _image_refs(images, staged, authority):
    """Index the tag, immutable reference and config digest for guest queries."""
    return {
        declaration.role: (
            f"{authority}/{image.local_name}", image.immutable_ref,
            image.identity.config_digest,
        )
        for declaration, image in zip(images, staged)
    }


def kubernetes_pods(guests, images):
    """Place the expected controller, worker and Flannel Pods for a scoped query."""
    pods = []
    for index, guest in enumerate(guests):
        name = guest.name.replace("_", "")
        for role in ("kube-proxy", "coredns", *(slot[0] for slot in KUBE_IMAGE_SLOTS
                                               if slot[3] and index == 0)):
            pods.append(pod(name, "kube-system", f"{role}-{name}",
                            {"containers": {role: role}}, images))
        pods.append(pod(name, "kube-flannel", f"kube-flannel-ds-{name}",
                        FLANNEL_CONTAINERS, images, immutable=True))
    return pods

class ScopedSoftwareCase(unittest.TestCase):
    """Own one isolated deployment with a mocked runner and real software plan."""

    def setUp(self):
        self.experiment = pinned_classification()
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
        declarations = self.plan.image_declarations
        self.staged = staged_images(declarations, self.authority)
        self.images = _image_refs(declarations, self.staged, self.authority)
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
        """Answer expected guest queries and reject unknown commands."""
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
        """Allow individual tests to alter the returned Pod set."""
        return kubernetes_pods(self.guests[:2], self.images)

    def execute(self, plan=None, guests=None, python_installations=None, invocation_dir=None):
        """Exercise the software phase using local process output and inert guest calls."""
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


def software_case(owner):
    """Clean up even if the scoped software fixture fails during setup."""
    fixture = ScopedSoftwareCase()
    owner.addCleanup(fixture.doCleanups)
    fixture.setUp()
    return fixture


def software_context(owner, descriptor, config):
    """Plan a provider on the fixture guests without changing the original owner's plan."""
    fixture = software_case(owner)
    selection = replace(fixture.experiment.software[0], descriptor=descriptor, config=config)
    resources = tuple(vm for vm in fixture.experiment.infrastructure.resources
                      if vm.vm_id in selection.assigned_vm_ids)
    actions = tuple(SimpleNamespace(action=action)
                    for action in descriptor.plan_actions(selection, resources))
    images = descriptor.plan_images(
        selection, "software.module:" + selection.id, resources, actions,
    )
    staged = staged_images(images, fixture.authority)
    fixture.images = _image_refs(images, staged, fixture.authority)
    targets = tuple((vm, guest) for vm in resources for guest in fixture.guests
                    if guest.vm_id == vm.vm_id)
    return fixture, SoftwareContext(
        selection, actions, targets, fixture.runner, fixture.key, fixture.known_hosts,
        fixture.root, images, staged, fixture.forwards, fixture.flannel_source, fixture.root,
    )
