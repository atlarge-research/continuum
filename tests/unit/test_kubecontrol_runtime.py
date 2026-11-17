"""Offline runtime composition and inert node-role failure ordering tests."""

# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access

import copy
from dataclasses import replace
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

from infrastructure.qemu import qemu
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_software_runtimes, software_action_groups
from modules.software.kubecontrol import descriptor, runtime
from modules.software.kubecontrol.node_artifact import NodeArtifact
from tests.unit import test_kubecontrol_inputs, test_scoped_software

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "roles/resource_manager/kubecontrol_node"
KUBECTL_TRACE = (
    b'I1116 23:50:34.594472    8318 kubectl.go:32] '
    b'%!s(int64=1794869434594450218) [CONTINUUM] 0400\n'
    b'I1116 23:50:34.643012    8318 kubectl.go:38] '
    b'%!s(int64=1794869434642997569) [CONTINUUM] 0402\n'
)
APPLY_JOB = 'kata-73c2507165794d8e81e6ceedd760c0f0-warmup'
KUBECTL_APPLY_TRACE = (
    b'I1117 06:20:51.719112   15846 kubectl.go:32] '
    b'%!s(int64=1794892851719092642) [CONTINUUM] 0400\n'
    b'I1117 06:20:52.389466   15846 apply.go:678] '
    b'%!s(int64=1794892852389445687) [CONTINUUM] 0401 job='
    + APPLY_JOB.encode() + b'\n'
    b'I1117 06:20:52.408003   15846 kubectl.go:38] '
    b'%!s(int64=1794892852407988645) [CONTINUUM] 0402\n'
)
SPEC = importlib.util.spec_from_file_location("kubecontrol_check_node",
                                            ROLE / "files/check_node.py")
CHECKER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECKER)


class KubecontrolRuntimeTests(unittest.TestCase):
    def test_kubectl_apply_policy_binds_only_complete_saved_job_records(self):
        self.assertTrue(runtime.accept_kubectl_apply_stderr(KUBECTL_APPLY_TRACE, APPLY_JOB))
        self.assertFalse(runtime.accept_kubectl_trace_stderr(KUBECTL_APPLY_TRACE))
        lines = KUBECTL_APPLY_TRACE.splitlines(keepends=True)
        for raw in (
                KUBECTL_TRACE, KUBECTL_APPLY_TRACE[:-1],
                KUBECTL_APPLY_TRACE+b'Error: unexpected\n',
                KUBECTL_APPLY_TRACE.replace(b'job='+APPLY_JOB.encode(), b'job=foreign'),
                KUBECTL_APPLY_TRACE.replace(b'apply.go:678', b'apply.go:679'),
                KUBECTL_APPLY_TRACE.replace(b'0401', b'0400'),
                KUBECTL_APPLY_TRACE.replace(b'52.389466   15846', b'52.389466   15847'),
                KUBECTL_APPLY_TRACE.replace(b'1794892852389445687', b'1794892851719092641'),
                KUBECTL_APPLY_TRACE.replace(b'1794892852407988645', b'9999999999999999999'),
                KUBECTL_APPLY_TRACE.replace(b'I1117', b'W1117', 1),
                KUBECTL_APPLY_TRACE.replace(b'I1117', b'I9999', 1),
                lines[0]+lines[2]+lines[1]):
            with self.subTest(raw=raw):
                self.assertFalse(runtime.accept_kubectl_apply_stderr(raw, APPLY_JOB))
        for name in ('foreign', '', APPLY_JOB+'\n', None):
            self.assertFalse(runtime.accept_kubectl_apply_stderr(KUBECTL_APPLY_TRACE, name))

    def artifact(self):
        return NodeArtifact(Path("/private/node.tar.gz"), "a" * 64,
                            {"version": "KUBE_GIT_VERSION='v1.27.0-16+abc.r03corr1'\n"},
                            {role: "b" * 64 for role in CHECKER.ROLES}, {})

    def test_actual_resolved_artifact_reaches_dispatch_base_recipe_and_thin_prepare(self):
        inputs = test_kubecontrol_inputs.KubecontrolInputTests()
        self.addCleanup(inputs.doCleanups)
        module, record, option = inputs.fixture()
        version = 'v1.27.0-16+abc.r03corr1'
        record['source']['version'] = "KUBE_GIT_VERSION='" + version + "'\n"
        inputs.save_manifest(module, record, option)
        directory = Path(option['archive']).parent
        options = {**inputs.options(), 'node_artifact': option}
        documents = {
            'environment': {'kind': 'ContinuumEnvironment', 'schema_version': 1,
                            'provider': {'name': 'qemu', 'config': {
                                'base_path': str(directory / 'runtime')}}},
            'software': {'kind': 'ContinuumSoftware', 'schema_version': 1,
                         'software': {'modules': [{
                             'id': 'columbo', 'type': 'kubecontrol',
                             'assign_to': {'match': {'tier': 'cloud'}}, 'config': options}]}},
            'experiment': {'kind': 'ContinuumExperiment', 'schema_version': 1,
                           'use': {'environment': './environment.yaml',
                                   'software': './software.yaml'},
                           'run': {'targets': ['infrastructure', 'software']},
                           'infrastructure': {'clusters': [{'id': 'cloud', 'tier': 'cloud',
                               'resources': {'vms': {'count': 2, 'spec': {
                                   'cores': 2, 'memory_gb': 4, 'cpu_quota': 1.0}}}}]}},
        }
        for name, document in documents.items():
            (directory / (name + '.yaml')).write_text(yaml.safe_dump(document))
        experiment = resolve_experiment(directory / 'experiment.yaml')
        selection, = experiment.software
        self.assertNotIsInstance(selection.config['node_artifact'], dict)
        prepared_lock = prepare_lock(experiment)
        admitted = load_software_runtimes(experiment, prepared_lock.plan, repo_root=ROOT)
        owner, = admitted
        self.assertEqual((owner.id, admitted[owner].module_type), ('columbo', 'kubecontrol'))
        actions = software_action_groups(experiment, prepared_lock.plan)[owner]
        pins = selection.config['image_pins']
        for invalid in (
            {**pins, 'foreign-role': pins['kube-proxy']},
            {**pins, 'kube-proxy': {**pins['kube-proxy'], 'extra': True}},
            {**pins, 'kube-proxy': 'invalid pin'},
        ):
            bad = replace(selection, config={**selection.config, 'image_pins': invalid})
            with self.subTest(pins=invalid), self.assertRaisesRegex(ValueError, 'image_pins'):
                runtime.preflight(experiment, prepared_lock.plan, bad, actions)
        recipe = runtime.base_recipe(selection, '127.0.0.1:5000')
        self.assertEqual(recipe.variables['rm_k8s_binary_override_tarball_path'], option['archive'])
        self.assertEqual(recipe.variables['rm_kubecontrol_node_archive_sha256'], option['sha256'])
        self.assertEqual(recipe.variables['rm_kubecontrol_node_expected_version'], version)
        self.assertEqual(set(json.loads(recipe.variables['rm_kubecontrol_node_members_json'])),
                         set(module.NODE_ROLES))
        context = SimpleNamespace(selection=selection)
        prepared = object()
        with mock.patch.object(runtime.kubernetes, 'prepare', return_value=prepared) as backend:
            self.assertIs(runtime.prepare(context), prepared)
        backend.assert_called_once_with(context, expected_binary_version=version,
                                        kubectl_stderr_policy=runtime.accept_kubectl_trace_stderr)

    def test_base_recipe_verifies_before_build_and_binds_only_scalar_inputs(self):
        selection = SimpleNamespace(config={"kube_version": "v1.27.0",
                                            "node_artifact": {"manifest_sha256": "c" * 64}})
        artifact = self.artifact()
        with mock.patch.object(runtime, "verify_node_artifact", return_value=artifact) as verify:
            recipe = runtime.base_recipe(selection, "127.0.0.1:5000")
        verify.assert_called_once_with(selection.config["node_artifact"])
        self.assertEqual(recipe.playbooks, ("modules/software/kubecontrol/base.yml",
                                           "playbooks/infrastructure/common_base_install.yml"))
        self.assertEqual(recipe.variables["rm_k8s_binary_override_tarball_path"],
                         str(artifact.archive))
        self.assertFalse(recipe.variables["continuum_install_binary_override"])
        self.assertTrue(all(isinstance(value, (str, int, bool, float))
                            for value in recipe.variables.values()))
        self.assertEqual(recipe.variables["rm_kubecontrol_node_expected_version"],
                         "v1.27.0-16+abc.r03corr1")
        with mock.patch.object(runtime, "verify_node_artifact",
                               side_effect=ValueError("corrupt")), \
                mock.patch.object(runtime.kubernetes, "base_recipe") as stock:
            with self.assertRaisesRegex(ValueError, "corrupt"):
                runtime.base_recipe(selection, "127.0.0.1:5000")
            stock.assert_not_called()

    def test_complete_shipped_base_recipe_passes_qemu_source_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "node.tar.gz"
            archive.write_bytes(b"explicit copied input; artifact verification tested separately")
            artifact = replace(self.artifact(), archive=archive)
            selection = SimpleNamespace(config={
                "kube_version": "v1.27.0",
                "node_artifact": {"manifest_sha256": "c" * 64},
            })
            with mock.patch.object(runtime, "verify_node_artifact", return_value=artifact):
                recipe = runtime.base_recipe(selection, "127.0.0.1:5000")
            config = {"base": str(ROOT), "infrastructure": {"wireless_network_preset": ""},
                      "domains": {"software": {"modules": [{
                          "id": "control", "type": "kubecontrol", "config": {},
                      }]}}}
            closure = qemu.validate_base_recipe_sources(config, recipe)
            for source in (ROOT / "modules/software/kubecontrol/base.yml",
                           ROLE / "tasks/main.yml", ROLE / "defaults/main.yml",
                           ROLE / "files/check_node.py"):
                self.assertIn(str(source), closure)

    def test_runtime_keeps_identity_and_custom_selection_during_prepare_and_preflight(self):
        helper = test_kubecontrol_inputs.KubecontrolInputTests()
        selection = SimpleNamespace(config=helper.resolve(helper.options()))
        context = SimpleNamespace(selection=selection)
        with mock.patch.object(runtime.kubernetes, "preflight") as preflight:
            runtime.preflight("experiment", "plan", selection, "actions")
            preflight.assert_called_once_with("experiment", "plan", selection, "actions")
        with mock.patch.object(runtime, "verify_node_artifact", return_value=self.artifact()), \
                mock.patch.object(runtime.kubernetes, "prepare",
                                  return_value="prepared") as prepare:
            self.assertEqual(runtime.prepare(context), "prepared")
            prepare.assert_called_once_with(context,
                expected_binary_version="v1.27.0-16+abc.r03corr1",
                kubectl_stderr_policy=runtime.accept_kubectl_trace_stderr)
        self.assertEqual(runtime.RUNTIME.module_type, "kubecontrol")
        self.assertIsNone(runtime.RUNTIME.verify_retained)
        self.assertTrue(all(selection.config["image_pins"][role]["source_ref"].startswith(
            "oci-archive:")
                            for role in ("kube-apiserver", "kube-controller-manager",
                                         "kube-scheduler", "kube-proxy")))

    def test_kubectl_stderr_policy_requires_the_complete_pinned_info_pair(self):
        self.assertTrue(runtime.accept_kubectl_trace_stderr(KUBECTL_TRACE))
        for raw in (b'', KUBECTL_TRACE.rstrip(b'\n'),
                    KUBECTL_TRACE.splitlines(keepends=True)[0],
                    KUBECTL_TRACE + b'Error from server: forbidden\n',
                    KUBECTL_TRACE.replace(b'I1116', b'E1116', 1),
                    KUBECTL_TRACE.replace(b'I1116', b'I9999'),
                    KUBECTL_TRACE.replace(b'I1116', b'I0000'),
                    KUBECTL_TRACE.replace(b'kubectl.go:32', b'other.go:32'),
                    KUBECTL_TRACE.replace(b'8318 kubectl.go:38', b'8319 kubectl.go:38'),
                    KUBECTL_TRACE.replace(b'1794869434642997569', b'1794869434594450217'),
                    KUBECTL_TRACE.replace(b'1794869434642997569', b'9999999999999999999'),
                    KUBECTL_TRACE.replace(b'0402', b'0400'),
                    b'\n'.join(reversed(KUBECTL_TRACE.rstrip(b'\n').split(b'\n'))) + b'\n'):
            with self.subTest(raw=raw):
                self.assertFalse(runtime.accept_kubectl_trace_stderr(raw))

    def test_kubectl_stderr_policy_accepts_year_rollover_with_ordered_native_epochs(self):
        raw = (
            b'I1231 23:59:59.999500    8318 kubectl.go:32] '
            b'%!s(int64=1798761599999500000) [CONTINUUM] 0400\n'
            b'I0101 00:00:00.000500    8318 kubectl.go:38] '
            b'%!s(int64=1798761600000500000) [CONTINUUM] 0402\n'
        )
        self.assertTrue(runtime.accept_kubectl_trace_stderr(raw))

    def test_source_version_preserves_derivative_and_rejects_other_cohorts(self):
        for value in ("v1.27.0", "v1.27.0-16+abc.r03corr1"):
            self.assertEqual(runtime.source_version({"version": value}), value)
        for value in ("v1.27.1", "v1.35.0", "fixture dirty derivative",
                      "KUBE_GIT_VERSION='v1.27.0'\nKUBE_GIT_VERSION='v1.27.0'"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                runtime.source_version({"version": value})

    def test_real_prepare_keeps_four_local_pins_through_assets_inventory_and_registry_checks(self):
        fixture = test_scoped_software.ScopedSoftwareTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        inputs = test_kubecontrol_inputs.KubecontrolInputTests()
        selection = replace(fixture.experiment.software[0], descriptor=descriptor.DESCRIPTOR,
                            config=inputs.resolve(inputs.options()))
        resources = tuple(vm for vm in fixture.experiment.infrastructure.resources
                          if vm.vm_id in selection.assigned_vm_ids)
        actions = tuple(SimpleNamespace(action=action) for action in
                        selection.descriptor.plan_actions(selection, resources))
        images = selection.descriptor.plan_images(selection, "software.module:" + selection.id,
                                                  resources, actions)
        staged = tuple(test_scoped_software.StagedImage(
            image.local_name,
            f"{fixture.authority}/{image.local_name.split(':')[0]}@{image.source_manifest_digest}",
            test_scoped_software.ImageIdentity(test_scoped_software.LeafManifest(
                image.source_manifest_digest,
                test_scoped_software.BlobDescriptor(image.expected_config_digest, 1, "config"), ()),
                "linux/amd64"), ((image.owner, image.role),)) for image in images)
        fixture.images = {image.role: (f"{fixture.authority}/{record.local_name}",
                                      record.immutable_ref, record.identity.config_digest)
                          for image, record in zip(images, staged)}
        version = "v1.27.0-16+abc.r03corr1"

        def command(arguments, **kwargs):
            if "version" in arguments and "kubeadm" in arguments:
                return [version], []
            return fixture.command(arguments, **kwargs)

        fixture.runner.run_command.side_effect = command
        context = SimpleNamespace(
            selection=selection, actions=actions,
            targets=tuple((vm, guest) for vm in resources for guest in fixture.guests
                          if guest.vm_id == vm.vm_id),
            runner=fixture.runner, ssh_key=fixture.key, known_hosts=fixture.known_hosts,
            scratch=fixture.root, images=images, staged_images=staged, forwards=fixture.forwards,
            flannel_source=fixture.flannel_source, evidence_root=fixture.root,
        )
        popen, node_queries = subprocess.Popen, []

        def local_query(argv, **kwargs):
            arguments = shlex.split(argv[-1])
            output, errors = fixture.command(['ssh', '--', argv[-2], *arguments])
            self.assertEqual(errors, [])
            if 'nodes' in arguments:
                node_queries.append(arguments)
                if len(node_queries) < 5:
                    document = json.loads(output[0])
                    document['items'][0]['status']['conditions'][0]['status'] = 'False'
                    output = [json.dumps(document)]
            program = 'import os;os.write(1,' + repr(('\n'.join(output)+'\n').encode())
            error = KUBECTL_TRACE if arguments[0] == 'kubectl' else b''
            program += ');os.write(2,' + repr(error) + ')'
            return popen([sys.executable, '-I', '-B', '-c', program], **kwargs)

        with mock.patch.object(runtime, "verify_node_artifact", return_value=self.artifact()), \
                mock.patch('modules.software.phase_execution.subprocess.Popen',
                           side_effect=local_query), \
                mock.patch('resource_manager.kubernetes.kubernetes.time.sleep'), \
                mock.patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                           hashlib.sha256(fixture.flannel_source).hexdigest()):
            prepared = runtime.prepare(context)
            prepared.after_action(0)
            prepared.after_action(1)
        self.assertEqual(len(node_queries), 5)
        streams = list(fixture.root.glob('query-*.stderr'))
        self.assertGreaterEqual(len(streams), 6)
        self.assertTrue(all(path.read_bytes() in (KUBECTL_TRACE, b'') for path in streams))
        info = [path for path in fixture.root.glob('query-*.json')
                if json.loads(path.read_bytes())['argv'][-1] == 'sudo -n crictl info']
        self.assertEqual(len(info), 4)
        self.assertTrue(all(path.with_suffix('.stderr').read_bytes() == b'' for path in info))
        inventory = prepared.inventories[0]["all"]
        self.assertEqual(set(inventory["children"]), {"cloudcontroller", "clouds"})
        self.assertEqual(inventory["vars"]["rm_k8s_control_plane_image_repository"],
                         fixture.authority)
        self.assertEqual(len(images), 9)
        self.assertEqual(sum(image.source_ref.startswith("oci-archive:") for image in images), 4)

    def test_source_identity_changes_recipe_identity(self):
        selection = SimpleNamespace(config={"kube_version": "v1.27.0",
                                            "node_artifact": {"manifest_sha256": "c" * 64}})
        first = self.artifact()
        second = copy.deepcopy(first)
        second.source["commit"] = "different explicit source"
        with mock.patch.object(runtime, "verify_node_artifact", side_effect=[first, second]):
            one = runtime.base_recipe(selection, "127.0.0.1:5000")
            two = runtime.base_recipe(selection, "127.0.0.1:5000")
        self.assertNotEqual(one.variables["rm_kubecontrol_node_source_sha256"],
                            two.variables["rm_kubecontrol_node_source_sha256"])


class NodeCheckerTests(unittest.TestCase):
    def test_elf_architecture_and_declarations_are_checked_without_binutils(self):
        path = Path("/usr/bin/true")
        interpreter, needed = CHECKER.elf_requirements(path)
        self.assertEqual(interpreter, "/lib64/ld-linux-x86-64.so.2")
        self.assertIn("libc.so.6", needed)
        declaration = {"CGO_ENABLED": "1", "ELF_needed_lines": [
            "[Requesting program interpreter: " + interpreter + "]",
            *["0x0000000000000001 (NEEDED) Shared library: [" + name + "]" for name in needed]]}
        self.assertEqual(CHECKER.declared_requirements(declaration), (interpreter, needed))
        declaration["ELF_needed_lines"].append("unrecognized requirement")
        with self.assertRaises(ValueError):
            CHECKER.declared_requirements(declaration)
        with tempfile.TemporaryDirectory() as directory:
            foreign = Path(directory) / "foreign"
            raw = bytearray(path.read_bytes())
            struct.pack_into("<H", raw, 18, 183)
            foreign.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "amd64"):
                CHECKER.elf_requirements(foreign)

    def test_zero_exit_does_not_admit_unresolved_native_symbols(self):
        for output in (b"libc.so.6 => not found\n", b"undefined symbol: foreign\n",
                       b"unresolved relocation\n"):
            def process(_arguments, fixture_output=output, **kwargs):
                kwargs["stdout"].write(fixture_output)
                return SimpleNamespace(returncode=0)
            with self.subTest(output=output), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.object(CHECKER.subprocess, "run", side_effect=process), \
                    self.assertRaisesRegex(ValueError, "loader/relocation"):
                CHECKER.run(["/usr/bin/ldd", "-r", "fixture"], directory)

    def test_actual_inert_binary_has_resolved_target_libraries_and_native_execution(self):
        interpreter, needed = CHECKER.elf_requirements(Path("/usr/bin/true"))
        with tempfile.TemporaryDirectory() as directory:
            observation = CHECKER.native_closure(Path("/usr/bin/true"), interpreter,
                                                needed, directory)
            self.assertTrue(needed <= set(observation["libraries"]))
            self.assertTrue(Path(observation["loader"]["path"]).is_absolute())
            self.assertEqual(CHECKER.run(["/usr/bin/true"], directory), "")

    def test_hash_or_declared_closure_failure_precedes_native_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = {"members": {}, "native": {}}
            interpreter, needed = CHECKER.elf_requirements(Path("/usr/bin/true"))
            for role in CHECKER.ROLES:
                path = root / role
                shutil.copyfile("/usr/bin/true", path)
                path.chmod(0o755)
                expected["members"][role] = CHECKER.file_hash(path)
                expected["native"][role] = {"CGO_ENABLED": "0", "ELF_needed_lines": []}
            with mock.patch.object(CHECKER, "native_closure") as native:
                with self.assertRaisesRegex(ValueError, "requirements differ"):
                    CHECKER.check(root, expected)
                native.assert_not_called()
                expected["members"]["kubelet"] = "0" * 64
                with self.assertRaisesRegex(ValueError, "hash differs"):
                    CHECKER.check(root, expected)
                native.assert_not_called()
            self.assertIsNotNone(interpreter)
            self.assertTrue(needed)


class NodeRoleTests(unittest.TestCase):
    def test_real_local_ansible_elf_failure_precedes_stop_and_cleans_private_stage(self):
        helper = test_kubecontrol_inputs.KubecontrolInputTests()
        self.addCleanup(helper.doCleanups)
        _module, manifest, option = helper.fixture()
        executable = Path(os.sys.executable).with_name("ansible-playbook")
        self.assertTrue(executable.is_file(), "Qualified environment must provide Ansible")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role_root = root / "roles/kubecontrol_node"
            shutil.copytree(ROLE, role_root)
            task_path = role_root / "tasks/main.yml"
            tasks = yaml.safe_load(task_path.read_text())
            marker = root / "STOP-WAS-REACHED"
            for task in tasks[2]["block"]:
                if "ansible.builtin.systemd" in task:
                    # Fail closed at either sentinel, even if a checker regression reaches it.
                    del task["ansible.builtin.systemd"]
                    task["ansible.builtin.command"] = {"argv": [str(os.sys.executable), "-c",
                        "from pathlib import Path; Path(" + repr(str(marker))
                        + ").touch(); raise SystemExit(1)"]}
            task_path.write_text(yaml.safe_dump(tasks, sort_keys=False))
            play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                     "become": False, "vars": {
                         "ansible_python_interpreter": os.sys.executable,
                         "ansible_remote_tmp": str(root / "remote"),
                         "rm_k8s_binary_override_tarball_path": option["archive"],
                         "rm_kubecontrol_node_archive_sha256": option["sha256"],
                         "rm_kubecontrol_node_manifest_sha256": option["manifest_sha256"],
                         "rm_kubecontrol_node_source_sha256": "a" * 64,
                         "rm_kubecontrol_node_expected_version": "v1.27.0",
                         "rm_kubecontrol_node_members_json": json.dumps({role:
                             manifest["node_members"]["kubernetes/node/bin/" + role]["sha256"]
                             for role in CHECKER.ROLES}),
                         "rm_kubecontrol_node_native_json": json.dumps(
                             manifest["native_requirements"]),
                     }, "roles": ["kubecontrol_node"]}]
            play_path = root / "play.yml"
            play_path.write_text(yaml.safe_dump(play))
            environment = {**os.environ, "ANSIBLE_ROLES_PATH": str(root / "roles"),
                           "ANSIBLE_LOCAL_TEMP": str(root / "local"),
                           "ANSIBLE_STDOUT_CALLBACK": "default",
                           "ANSIBLE_NOCOLOR": "1"}
            result = subprocess.run([str(executable), "-i", "localhost,", str(play_path)],
                                    env=environment, capture_output=True, text=True,
                                    check=False, timeout=60)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Invalid ELF section bounds", result.stdout + result.stderr)
            self.assertNotIn("TASK [kubecontrol_node : Stop kubelet", result.stdout)
            self.assertFalse(marker.exists())
            self.assertIn("Remove only this invocation", result.stdout)


if __name__ == "__main__":
    unittest.main()
