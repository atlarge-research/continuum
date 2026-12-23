"""Physical host admission, playbook environment and workspace permissions."""

import copy
import hashlib
import json
import os
import pathlib
import shlex
import sys
import tempfile
import subprocess
import unittest
from unittest import mock

from infrastructure.qemu import qemu as qemu_module
from infrastructure import ansible as infrastructure_ansible
from infrastructure import infrastructure as infrastructure_module
from infrastructure import machine as machine_module
from infrastructure.machine import Machine
from tests.unit.pilot_fixtures import successful_play


class PhysicalPythonAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.machine = Machine("local", True)
        self.config = {"base": str(pathlib.Path(__file__).resolve().parents[2])}
        self.observation = {
            "identity": {"user": self.machine.user, "uid": os.geteuid(),
                         "machine_id": "a" * 32, "boot_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                         "executable": sys.executable, "canonical": "/private/python",
                         "sha256": "c" * 64, "version": [3, 12, 16]},
            "time": 100.0, "monotonic": 10.0, "finished": 101.0,
            "redirects": [],
            "TLS": [{"hostname": "cloud-images.ubuntu.com", "not_before": 0.0,
                     "not_after": 1000.0, "verify_mode": 2, "check_hostname": True}],
            "origin": {"source": infrastructure_ansible._PHYSICAL_ORIGIN,
                       "final": infrastructure_ansible._PHYSICAL_ORIGIN, "body_bytes": 0},
        }

    def test_physical_module_probe_checks_both_streams_even_on_zero_exit(self):
        """Admit the original probe bytes only when all host counters are clean."""

        def finish(_command, *, stdout, stderr, **_kwargs):
            stdout.write(output)
            stderr.write(error)
            return mock.Mock(returncode=0, **{"poll.return_value": 0})

        header = b"PLAY RECAP *****\n"
        clean = (header + b"physical : ok=2 changed=0 unreachable=0 failed=0 "
                 b"skipped=0 rescued=0 ignored=0\n")
        with (
            mock.patch.object(subprocess, "Popen", side_effect=finish),
            mock.patch.object(infrastructure_ansible, "_physical_core_identity",
                              return_value="core"),
            mock.patch.object(infrastructure_ansible, "_physical_observe",
                              return_value=self.observation),
        ):
            output, error = clean, b"[WARNING]: sample\n"
            proofs = infrastructure_ansible.admit_physical_python(self.config, (self.machine,))
            proof = proofs["local"]
            self.assertEqual(proof.native_output, (output + error).decode())
            self.assertEqual(proof.native_sha256, hashlib.sha256(output + error).hexdigest())
            for output, error in (
                (clean.replace(b"failed=0", b"failed=1"), b""),
                (clean, clean.replace(b"unreachable=0", b"unreachable=1")),
                (b"skipping: no hosts matched\n" + header, b""),
                (b"", clean),
                (clean.replace(b"physical", b"vm_1"), b""),
                (clean.replace(b"ok=2", b"ok=1").replace(b"skipped=0", b"skipped=1"), b""),
                (clean.replace(b"ignored=0", b"ignored=1"), b""),
            ):
                with self.subTest(output=output), self.assertRaisesRegex(ValueError, "Core module"):
                    infrastructure_ansible.admit_physical_python(self.config, (self.machine,))

    def test_worker_probe_uses_operator_trust_before_guest_pins_exist(self):
        """The prerequisite command runs before any guest SSH options are present."""
        worker = Machine(f"{self.machine.user}@192.0.2.1", False)

        def finish(command, *, stdout, env, **_kwargs):
            inventory = pathlib.Path(command[command.index("-i") + 1])
            host = json.loads(inventory.read_bytes())["all"]["hosts"]["physical"]
            self.assertEqual(host["ansible_host"], worker.ip)
            self.assertIs(host["ansible_become"], False)
            self.assertEqual(env["ANSIBLE_BECOME"], "False")
            self.assertEqual(env["ANSIBLE_REMOTE_TMP"], "~/.continuum-physical-python/tmp")
            self.assertEqual(env.get("ANSIBLE_HOST_KEY_CHECKING"), "True")
            args = shlex.split(env["ANSIBLE_SSH_ARGS"])
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIn("ControlMaster=no", args)
            self.assertIn("ControlPath=none", args)
            self.assertFalse(any("KnownHostsFile" in arg for arg in args))
            self.assertNotIn("ANSIBLE_SSH_HOST_KEY_CHECKING", env)
            stdout.write(b"PLAY RECAP *****\nphysical : ok=2 changed=0 unreachable=0 failed=0 "
                         b"skipped=0 rescued=0 ignored=0\n")
            return mock.Mock(returncode=0, **{"poll.return_value": 0})

        with (
            mock.patch.dict(os.environ, {"ANSIBLE_SSH_HOST_KEY_CHECKING": "False"}),
            mock.patch.object(subprocess, "Popen", side_effect=finish),
            mock.patch.object(infrastructure_ansible, "_physical_core_identity",
                              return_value="core"),
            mock.patch.object(infrastructure_ansible, "_physical_observe",
                              return_value=self.observation),
        ):
            infrastructure_ansible.admit_physical_python(self.config, (worker,))

    def test_scoped_callback_pins_builtin_after_hostile_environment(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {
            "ANSIBLE_STDOUT_CALLBACK": "hostile", "ANSIBLE_COLLECTIONS_PATH": "/ambient",
            "ANSIBLE_CALLBACK_PLUGINS": "/ambient/plugins",
        }):
            config = {"base": directory, "infrastructure": {"base_path": directory},
                      "ssh_pinned_host_keys": True, "ssh_known_hosts_file": "/private/known_hosts"}
            runner = infrastructure_ansible.AnsibleRunner(config, (self.machine,))
            environment = runner._env({
                "ANSIBLE_STDOUT_CALLBACK": "caller", "ANSIBLE_COLLECTIONS_PATH": "/caller",
                "ANSIBLE_CALLBACK_PLUGINS": "/caller/plugins",
                "ANSIBLE_CALLBACK_RESULT_FORMAT": "json", "ANSIBLE_CALLBACK_FORMAT_PRETTY": "True",
                "ANSIBLE_HOST_KEY_CHECKING": "False",
            })
        self.assertEqual(environment["ANSIBLE_STDOUT_CALLBACK"], "ansible.builtin.default")
        self.assertEqual(environment["ANSIBLE_CALLBACK_RESULT_FORMAT"], "yaml")
        self.assertEqual(environment["ANSIBLE_CALLBACK_FORMAT_PRETTY"], "False")
        self.assertEqual(environment["ANSIBLE_HOST_KEY_CHECKING"], "True")
        self.assertNotIn("ANSIBLE_COLLECTIONS_PATH", environment)
        self.assertNotIn("ANSIBLE_CALLBACK_PLUGINS", environment)

    def test_physical_inventory_uses_operator_trust_and_guest_inventory_keeps_pins(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {
            'ANSIBLE_SSH_ARGS': '-o StrictHostKeyChecking=no -o UserKnownHostsFile=/ambient',
        }):
            config = {'base': directory, 'infrastructure': {'base_path': directory},
                      'ssh_pinned_host_keys': True, 'ssh_known_hosts_file': '/private/guest-pins'}
            runner = infrastructure_ansible.AnsibleRunner(config, (self.machine,))
            for inventory in ('machine', 'machines', 'physical', 'vms'):
                for batch in (False, True):
                    with self.subTest(inventory=inventory, batch=batch), mock.patch.object(
                        self.machine, 'process', return_value=[[[], []]],
                    ) as process:
                        options = {'inventory': inventory,
                                   'env': {'ANSIBLE_SSH_ARGS': '-o StrictHostKeyChecking=no',
                                           'ANSIBLE_SSH_EXTRA_ARGS': '-o UserKnownHostsFile=/other',
                                           'ANSIBLE_SSH_HOST_KEY_CHECKING': 'False',
                                           'ANSIBLE_CONFIG': '/other.cfg',
                                           'ANSIBLE_BECOME': 'True'}}
                        if batch:
                            runner.run_playbooks(['fixture.yml'], **options)
                        else:
                            runner.run_playbook('fixture.yml', **options)
                        environment = process.call_args.kwargs['env']
                        arguments = shlex.split(environment['ANSIBLE_SSH_ARGS'])
                        self.assertIn('StrictHostKeyChecking=yes', arguments)
                        self.assertIn('ControlMaster=no', arguments)
                        self.assertIn('ControlPath=none', arguments)
                        self.assertEqual(environment['ANSIBLE_HOST_KEY_CHECKING'], 'True')
                        if inventory == 'vms':
                            self.assertIn('UserKnownHostsFile="/private/guest-pins"', arguments)
                            self.assertIn('HostKeyAlgorithms=ssh-ed25519', arguments)
                        else:
                            self.assertEqual(environment['ANSIBLE_CONFIG'], runner.ansible_config)
                            self.assertEqual(environment['ANSIBLE_BECOME'], 'False')
                            self.assertNotIn('ANSIBLE_SSH_EXTRA_ARGS', environment)
                            self.assertNotIn('ANSIBLE_SSH_HOST_KEY_CHECKING', environment)
                            self.assertFalse(any(option.startswith(('UserKnownHostsFile=',
                                'GlobalKnownHostsFile=', 'HostKeyAlgorithms='))
                                for option in arguments))

    def test_physical_callback_requires_exact_typed_bound_proof(self):
        output = "native stdout"
        proof = infrastructure_ansible.PhysicalPythonProof(
            (self.machine.name, True, self.machine.user, self.machine.ip), sys.executable,
            "core", json.dumps(self.observation), hashlib.sha256(output.encode()).hexdigest(), output,
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            infrastructure_ansible, "_physical_core_identity", return_value="core",
        ):
            config = {"base": directory, "infrastructure": {"base_path": directory},
                      "physical_python_proofs": {"local": proof}}
            runner = infrastructure_ansible.AnsibleRunner(config, (self.machine,))
            self.assertEqual(runner._env()["ANSIBLE_STDOUT_CALLBACK"], "ansible.builtin.default")
            for invalid in ({}, {"local": {}}, {"other": proof}):
                config["physical_python_proofs"] = invalid
                with self.assertRaises(ValueError):
                    runner._env()
            config["physical_python_proofs"] = {"local": proof}
            with mock.patch.object(infrastructure_ansible, "_physical_core_identity", return_value="other"):
                with self.assertRaises(ValueError):
                    runner._env()

    def test_legacy_callback_retained_and_internal_scope_is_strict(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {
            "ANSIBLE_STDOUT_CALLBACK": "legacy", "ANSIBLE_COLLECTIONS_PATH": "/legacy",
        }):
            runner = infrastructure_ansible.AnsibleRunner(
                {"base": directory, "infrastructure": {"base_path": directory}}, (self.machine,),
            )
            self.assertEqual(runner._env()["ANSIBLE_STDOUT_CALLBACK"], "legacy")
            self.assertEqual(runner._env()["ANSIBLE_COLLECTIONS_PATH"], "/legacy")
            self.assertEqual(runner._env(scoped=True)["ANSIBLE_STDOUT_CALLBACK"],
                             "ansible.builtin.default")
            with self.assertRaises(ValueError):
                runner._env(scoped={"admitted": True})

    def test_scoped_playbook_pins_builtin_without_ambient_collection_paths(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {
            "ANSIBLE_STDOUT_CALLBACK": "hostile", "ANSIBLE_COLLECTIONS_PATH": "/ambient",
            "ANSIBLE_FORCE_COLOR": "1", "ANSIBLE_NOCOWS": "0", "ANSIBLE_LOG_PATH": "/ambient",
        }):
            pathlib.Path(directory, "play.yml").write_text("---\n[]\n")
            executor = mock.Mock()
            executor.process.return_value = [successful_play()]
            runner = infrastructure_ansible.AnsibleRunner(
                {"base": directory, "infrastructure": {"base_path": directory}}, (executor,),
            )
            runner.run_scoped_playbook("play.yml", "/private/inventory", ("vm_1",),
                                       "/private/known_hosts")
            environment = executor.process.call_args.kwargs["env"]
        self.assertEqual(environment["ANSIBLE_STDOUT_CALLBACK"], "ansible.builtin.default")
        self.assertNotIn("ANSIBLE_COLLECTIONS_PATH", environment)
        self.assertNotIn("ANSIBLE_LOG_PATH", environment)
        self.assertEqual(environment["ANSIBLE_NOCOWS"], "1")
        self.assertEqual(environment["ANSIBLE_NOCOLOR"], "1")
        self.assertEqual(environment["ANSIBLE_FORCE_COLOR"], "0")
        self.assertIs(executor.process.call_args.kwargs["report_nonzero"], True)

    def test_probe_redirects_keep_head_and_record_each_hop(self):
        import ast
        import urllib.request

        source = ast.parse(infrastructure_ansible._PHYSICAL_PROBE)
        self.assertFalse(any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                             and node.func.attr == "read" for node in ast.walk(source)))
        definitions = [node for node in ast.walk(source)
                       if isinstance(node, (ast.FunctionDef, ast.ClassDef))
                       and node.name in ("approved", "Redirect")]
        namespace = {
            "urllib": urllib,
            "expected": urllib.parse.urlsplit(infrastructure_ansible._PHYSICAL_ORIGIN),
            "result": {"redirects": []},
        }
        exec(compile(ast.Module(body=definitions, type_ignores=[]), "probe-redirect", "exec"),
             namespace)
        redirect = namespace["Redirect"]()
        request = urllib.request.Request(infrastructure_ansible._PHYSICAL_ORIGIN, method="HEAD")
        for status, target in ((301, "https://cloud-images.ubuntu.com/first"),
                               (302, "https://cloud-images.ubuntu.com/final")):
            previous = request.full_url
            request = redirect.redirect_request(request, None, status, "Moved", {}, target)
            self.assertEqual(request.get_method(), "HEAD")
            self.assertIsNone(request.data)
            self.assertEqual(namespace["result"]["redirects"][-1], {
                "source": previous, "status": status, "target": target,
            })
        with self.assertRaisesRegex(ValueError, "unapproved redirect"):
            redirect.redirect_request(request, None, 302, "Moved", {},
                                      "https://cloud-images.ubuntu.com/third")
        for target in ("http://cloud-images.ubuntu.com/file", "https://foreign.example/file",
                       "https://cloud-images.ubuntu.com:8443/file",
                       "https://user@cloud-images.ubuntu.com/file"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                namespace["Redirect"]().redirect_request(request, None, 302, "Moved", {}, target)

    def test_cached_proof_requires_native_output_and_hash_before_probe(self):
        for native_hash, output in (("", ""), ("wrong", "native stdout"),
                                    (hashlib.sha256(b"").hexdigest(), ""), ("d" * 64, 17)):
            proof = infrastructure_ansible.PhysicalPythonProof(
                (self.machine.name, True, self.machine.user, self.machine.ip), sys.executable,
                "core", json.dumps(self.observation), native_hash, output,
            )
            with (
                self.subTest(native_hash=native_hash, output=output),
                mock.patch.object(infrastructure_ansible, "_physical_core_identity", return_value="core"),
                mock.patch.object(infrastructure_ansible, "_physical_observe",
                                  return_value=self.observation) as observe,
                mock.patch.object(infrastructure_ansible, "_physical_native") as native,
                self.assertRaisesRegex(ValueError, "native"),
            ):
                infrastructure_ansible.admit_physical_python(
                    self.config, (self.machine,), proofs={"local": proof},
                )
            observe.assert_not_called()
            native.assert_not_called()

    def test_redirect_codec_requires_exact_bounded_https_chain(self):
        original = infrastructure_ansible._PHYSICAL_ORIGIN
        final = "https://cloud-images.ubuntu.com/final"
        valid = [{"source": original, "status": 302, "target": final}]
        cases = [(valid, final, True), (valid, original, False), (valid * 3, final, False),
                 ([{"source": "wrong", "status": 302, "target": final}], final, False),
                 ([{"source": original, "status": True, "target": final}], final, False),
                 ([{"source": original, "status": 302, "target": "http://cloud-images.ubuntu.com/final"}], final, False),
                 ([{"source": original, "status": 302, "target": "https://foreign.example/final"}], final, False)]
        for history, destination, accepted in cases:
            observation = copy.deepcopy(self.observation)
            observation["redirects"] = history
            observation["origin"]["final"] = destination
            with self.subTest(history=history, destination=destination), mock.patch.object(
                self.machine, "process", return_value=[([json.dumps(observation)], [])],
            ):
                if accepted:
                    result = infrastructure_ansible._physical_observe(
                        self.config, self.machine, sys.executable, original,
                    )
                    self.assertEqual(result["redirects"], history)
                else:
                    with self.assertRaisesRegex(ValueError, "redirect"):
                        infrastructure_ansible._physical_observe(
                            self.config, self.machine, sys.executable, original,
                        )

    def test_actual_probe_codec_rejects_malformed_identity_tls_and_clock(self):
        variants = []
        for section, key, value in (("identity", "uid", True),
                                    ("identity", "version", [3, 8, 10]),
                                    ("identity", "user", "someone_else"),
                                    ("origin", "body_bytes", 1)):
            item = copy.deepcopy(self.observation)
            item[section][key] = value
            variants.append(item)
        for key, value in (("time", float("nan")), ("finished", 99), ("TLS", [])):
            item = copy.deepcopy(self.observation)
            item[key] = value
            variants.append(item)
        for item in variants:
            with self.subTest(item=item), mock.patch.object(
                self.machine, "process", return_value=[([json.dumps(item)], [])],
            ), self.assertRaises((ValueError, TypeError)):
                infrastructure_ansible._physical_observe(
                    self.config, self.machine, sys.executable, infrastructure_ansible._PHYSICAL_ORIGIN,
                )

    def test_duplicate_probe_keys_and_failed_transport_reject(self):
        for result in [(["{\"identity\":1,\"identity\":2}"], []),
                       ([], ["timed out"]), (["x" * 196609], [])]:
            with mock.patch.object(self.machine, "process", return_value=[result]), \
                 self.assertRaises(ValueError):
                infrastructure_ansible._physical_observe(
                    self.config, self.machine, sys.executable, infrastructure_ansible._PHYSICAL_ORIGIN,
                )

    def test_typed_proof_recheck_has_no_new_head_or_native_effect(self):
        observation = copy.deepcopy(self.observation)
        after = copy.deepcopy(observation)
        after["time"], after["monotonic"] = 102.0, 12.0
        with (
            mock.patch.object(infrastructure_ansible, "_physical_core_identity", return_value="core"),
            mock.patch.object(infrastructure_ansible, "_physical_observe",
                              side_effect=[observation, after, after]) as observe,
            mock.patch.object(infrastructure_ansible, "_physical_native",
                              return_value=(hashlib.sha256(b"native stdout").hexdigest(),
                                            "native stdout")) as native,
        ):
            proofs = infrastructure_ansible.admit_physical_python(self.config, (self.machine,))
            self.assertIsInstance(proofs["local"], infrastructure_ansible.PhysicalPythonProof)
            checked = infrastructure_ansible.admit_physical_python(
                self.config, (self.machine,), proofs=proofs,
            )
        self.assertIs(checked["local"], proofs["local"])
        self.assertEqual(native.call_count, 1)
        self.assertFalse(observe.call_args_list[0].kwargs["identity_only"])
        self.assertTrue(all(call.kwargs["identity_only"] for call in observe.call_args_list[1:]))

    def test_jammy_selects_exact_origin_and_cannot_reuse_a_focal_tls_proof(self):
        from modules.infrastructure.qemu.guest_images import guest_image

        source = guest_image("22.04").source_url
        self.config["infrastructure"] = {"guest_release": "22.04"}
        observation = copy.deepcopy(self.observation)
        observation["origin"].update(source=source, final=source)
        native = "native stdout"
        with (
            mock.patch.object(infrastructure_ansible, "_physical_core_identity", return_value="core"),
            mock.patch.object(infrastructure_ansible, "_physical_observe",
                              return_value=observation) as observe,
            mock.patch.object(infrastructure_ansible, "_physical_native",
                              return_value=(hashlib.sha256(native.encode()).hexdigest(), native)),
        ):
            infrastructure_ansible.admit_physical_python(self.config, (self.machine,))
            self.assertTrue(all(call.args[3] == source for call in observe.call_args_list))
            old = infrastructure_ansible.PhysicalPythonProof(
                (self.machine.name, True, self.machine.user, self.machine.ip), sys.executable,
                "core", json.dumps(self.observation), hashlib.sha256(native.encode()).hexdigest(),
                native,
            )
            with self.assertRaisesRegex(ValueError, "changed or expired"):
                infrastructure_ansible.admit_physical_python(
                    self.config, (self.machine,), proofs={"local": old},
                )

    def test_expired_changed_and_incomplete_proofs_reject(self):
        proof = infrastructure_ansible.PhysicalPythonProof(
            (self.machine.name, True, self.machine.user, self.machine.ip), sys.executable,
            "core", json.dumps(self.observation), hashlib.sha256(b"native stdout").hexdigest(),
            "native stdout",
        )
        for mutation in ("expiry", "clock", "boot", "trust"):
            observed = copy.deepcopy(self.observation)
            if mutation == "expiry":
                observed["time"], observed["monotonic"] = 401.0, 311.0
            elif mutation == "clock":
                observed["time"] = 99.0
            else:
                observed["identity"][mutation] = "changed"
            with (
                self.subTest(mutation=mutation),
                mock.patch.object(infrastructure_ansible, "_physical_core_identity", return_value="core"),
                mock.patch.object(infrastructure_ansible, "_physical_observe", return_value=observed),
                self.assertRaisesRegex(ValueError, "changed or expired"),
            ):
                infrastructure_ansible.admit_physical_python(
                    self.config, (self.machine,), proofs={"local": proof},
                )
        with mock.patch.object(infrastructure_ansible, "_physical_core_identity", return_value="core"), \
             self.assertRaisesRegex(ValueError, "coverage"):
            infrastructure_ansible.admit_physical_python(self.config, (self.machine,), proofs={})

    def test_remote_candidate_is_system_python(self):
        worker = Machine("owner@worker.example", False)
        self.assertEqual(infrastructure_ansible._physical_interpreter(worker), "/usr/bin/python3")

    def test_remote_physical_probe_preserves_literal_source_at_ssh_shell_boundary(self):
        """Exercise the real Machine SSH argv, below the earlier process mock boundary."""
        worker = Machine('owner@worker.example', False)
        observed = copy.deepcopy(self.observation)
        observed['identity'].update(user='owner', executable='/usr/bin/python3', version=[3, 10, 12])
        with mock.patch.object(machine_module, '_run_bounded_command',
                               return_value=[([json.dumps(observed)], [])]) as dispatch:
            result = infrastructure_ansible._physical_observe(
                self.config, worker, '/usr/bin/python3', infrastructure_ansible._PHYSICAL_ORIGIN)
        argv, shell, _executable, _environment, timeout = dispatch.call_args.args
        target = argv.index(worker.name)
        # OpenSSH concatenates these operands into the command interpreted by the remote shell.
        actual = shlex.split(' '.join(argv[target + 1:]))
        self.assertEqual(actual, ['/usr/bin/python3', '-I', '-B', '-c',
                                  infrastructure_ansible._PHYSICAL_PROBE, 'TLS',
                                  infrastructure_ansible._PHYSICAL_ORIGIN])
        self.assertFalse(shell)
        self.assertEqual(timeout, 40)
        self.assertEqual(result['identity']['version'], [3, 10, 12])

    def test_remote_codec_uses_actual_target_version_range(self):
        worker = Machine("owner@worker.example", False)
        for version in ([3, 9, 1], [3, 10, 14], [3, 12, 3], [3, 14, 0],
                        [3, 8, 10], [3, 15, 0]):
            observed = copy.deepcopy(self.observation)
            observed["identity"].update(user="owner", executable="/usr/bin/python3",
                                         version=version)
            with self.subTest(version=version), mock.patch.object(
                worker, "process", return_value=[([json.dumps(observed)], [])],
            ):
                if version in ([3, 8, 10], [3, 15, 0]):
                    with self.assertRaises(ValueError):
                        infrastructure_ansible._physical_observe(
                            self.config, worker, "/usr/bin/python3",
                            infrastructure_ansible._PHYSICAL_ORIGIN,
                        )
                else:
                    result = infrastructure_ansible._physical_observe(
                        self.config, worker, "/usr/bin/python3",
                        infrastructure_ansible._PHYSICAL_ORIGIN,
                    )
                    self.assertEqual(result["identity"]["version"], version)

    def test_missing_local_candidate_and_unapproved_source_reject_before_probe(self):
        with mock.patch.object(infrastructure_ansible.sys, "executable", "/missing/python"), \
             self.assertRaises(ValueError):
            infrastructure_ansible._physical_interpreter(self.machine)
        with mock.patch("yaml.safe_load", return_value={"qemu_os_image_source_url": "http://bad"}), \
             mock.patch.object(infrastructure_ansible, "_physical_observe") as observe, \
             self.assertRaisesRegex(ValueError, "approved"):
            infrastructure_ansible.admit_physical_python(self.config, (self.machine,))
        observe.assert_not_called()

    def test_direct_start_physical_failure_precedes_keys_and_staging(self):
        with (
            mock.patch.object(qemu_module, "validate_canonical_base_install"),
            mock.patch.object(infrastructure_ansible, "admit_physical_python",
                              side_effect=ValueError("physical TLS failed")),
            mock.patch.object(infrastructure_module, "create_keypair") as keys,
            mock.patch.object(infrastructure_ansible, "AnsibleRunner") as runner,
            self.assertRaisesRegex(ValueError, "physical TLS failed"),
        ):
            qemu_module.start(self.config, (self.machine,))
        keys.assert_not_called()
        runner.assert_not_called()


class QemuMachinePlaybookEnvTests(unittest.TestCase):
    def test_physical_local_override_keeps_remote_system_interpreter(self):
        with tempfile.TemporaryDirectory() as directory:
            config = {
                "tmp_dir": directory, "username": "owner",
                "domains": {"run": {"targets": ["infrastructure"]}},
                "infrastructure": {"base_path": directory, "cloud_nodes": 0,
                                   "edge_nodes": 0, "endpoint_nodes": 0},
            }
            local, remote = Machine("local", True), Machine("owner@worker.example", False)
            local.base_names = remote.base_names = ["base_cloud_owner"]
            infrastructure_ansible.create_inventory_machine(config, (local, remote))
            inventory = pathlib.Path(directory, "inventory").read_text()
            local_line = next(line for line in inventory.splitlines()
                              if line.startswith("localhost "))
            remote_line = next(line for line in inventory.splitlines()
                               if "ansible_host=worker.example" in line)
            self.assertIn("ansible_python_interpreter=" + shlex.quote(sys.executable), local_line)
            self.assertNotIn(sys.executable, remote_line)
            self.assertIn("ansible_python_interpreter=/usr/bin/python3\n", inventory)

    def test_physical_inventory_enforces_strict_host_keys(self):
        """Set the Ansible plugin switch and the strict OpenSSH policy for workers."""
        with tempfile.TemporaryDirectory() as directory:
            config = {
                "tmp_dir": directory,
                "username": "owner",
                "domains": {"run": {"targets": ["infrastructure"]}},
                "infrastructure": {
                    "base_path": directory,
                    "cloud_nodes": 0,
                    "edge_nodes": 0,
                    "endpoint_nodes": 0,
                },
            }
            worker = Machine("owner@worker.example", False)
            worker.base_names = ["base_cloud_owner"]
            infrastructure_ansible.create_inventory_machine(config, [worker])
            inventory = pathlib.Path(directory, "inventory").read_text(encoding="utf-8")

        self.assertIn("ansible_host_key_checking=True\n", inventory)
        self.assertIn(
            "ansible_ssh_common_args='-o StrictHostKeyChecking=yes -o ControlPath=none'\n",
            inventory,
        )
        self.assertIn("ansible_host=worker.example", inventory)

    def test_ansible_runner_uses_base_path_local_tmp(self):
        with tempfile.TemporaryDirectory() as tempdir:
            machine = mock.Mock()
            config = {
                "base": tempdir,
                "infrastructure": {"base_path": tempdir},
                "username": "continuum-smoke",
            }

            with mock.patch.dict("os.environ", {}, clear=False):
                runner = infrastructure_ansible.AnsibleRunner(config, [machine])
                self.assertEqual(os.environ["ANSIBLE_LOCAL_TEMP"], runner.ansible_local_tmp)
                self.assertEqual(os.environ["ANSIBLE_REMOTE_TMP"], runner.ansible_remote_tmp)

            self.assertEqual(
                runner.ansible_local_tmp,
                str(pathlib.Path(tempdir) / ".continuum" / "ansible" / "tmp"),
            )
            self.assertEqual(runner.ansible_remote_tmp, "~/.continuum-ansible-continuum-smoke/tmp")
            self.assertTrue(pathlib.Path(runner.ansible_local_tmp).is_dir())

    def test_ansible_runner_merges_default_env_with_call_env(self):
        with tempfile.TemporaryDirectory() as tempdir:
            machine = mock.Mock()
            machine.process.return_value = [([], [])]
            config = {
                "base": tempdir,
                "infrastructure": {"base_path": tempdir},
                "username": "continuum-smoke",
            }
            runner = infrastructure_ansible.AnsibleRunner(config, [machine])

            runner.run_playbook("playbooks/resource_manager/k8s_cluster.yml", env={"ANSIBLE_BECOME": "False"})

            passed_env = machine.process.call_args.kwargs["env"]
            self.assertEqual(passed_env["ANSIBLE_CONFIG"], runner.ansible_config)
            self.assertEqual(passed_env["ANSIBLE_LOCAL_TEMP"], runner.ansible_local_tmp)
            self.assertEqual(passed_env["ANSIBLE_REMOTE_TMP"], runner.ansible_remote_tmp)
            self.assertEqual(passed_env["ANSIBLE_BECOME"], "False")

    def test_ansible_runner_prefers_interpreter_local_ansible_playbook(self):
        with tempfile.TemporaryDirectory() as tempdir:
            machine = mock.Mock()
            config = {
                "base": tempdir,
                "infrastructure": {"base_path": tempdir},
            }
            fake_bin = pathlib.Path(tempdir) / "bin"
            fake_bin.mkdir()
            fake_playbook = fake_bin / "ansible-playbook"
            fake_playbook.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_playbook.chmod(0o755)

            with mock.patch("infrastructure.ansible.sys.executable", str(fake_bin / "python3")):
                runner = infrastructure_ansible.AnsibleRunner(config, [machine])

            self.assertEqual(runner.ansible_playbook_bin, str(fake_playbook))

    def test_os_image_uses_physical_inventory(self):
        """Image preparation selects the unprivileged physical runner."""
        machine = mock.Mock()
        machine.name = "local"
        machine.process.return_value = [([], ["missing image"])]
        runner = mock.Mock()
        config = {"infrastructure": {"base_path": "/tmp/continuum"}}

        qemu_module.os_image(config, [machine], runner=runner)

        runner.run_playbook.assert_called_once_with(
            "playbooks/infrastructure/qemu_prepare_os.yml",
            inventory="machine",
        )

    def test_start_vms_uses_physical_inventory(self):
        """Cleanup and VM creation use the same physical host policy."""
        runner = mock.Mock()
        runner.run_playbook.return_value = ([], [])
        config = {
            "infrastructure": {
                "cloud_nodes": 1,
                "edge_nodes": 0,
                "endpoint_nodes": 0,
                "base_path": "/tmp/continuum",
            }
        }
        machine = mock.Mock()
        machine.cloud_controller_names = []
        machine.cloud_names = ["cloud0"]
        machine.edge_names = []
        machine.endpoint_names = []
        machine.base_names = ["base_cloud_kubernetes0"]
        machine.cloud_controller = 0
        machine.clouds = 1
        machine.edges = 0
        machine.endpoints = 0
        machines = [machine]

        with mock.patch.object(qemu_module, "os_image"), mock.patch.object(
            qemu_module, "base_image"
        ), mock.patch.object(qemu_module, "launch_vms", return_value=[]):
            qemu_module.start_vms(config, machines, runner=runner)

        self.assertEqual(
            runner.run_playbook.call_args_list[0],
            mock.call(
                "playbooks/infrastructure/qemu_cleanup.yml",
                inventory="machine",
            ),
        )
        self.assertEqual(
            runner.run_playbook.call_args_list[1],
            mock.call(
                "playbooks/infrastructure/qemu_create_vms.yml",
                inventory="machine",
                extra_vars=mock.ANY,
            ),
        )


class InfrastructureWorkspacePermissionTests(unittest.TestCase):
    def test_create_keypair_creates_local_keys_without_shell_compound_command(self):
        machine = mock.Mock()
        machine.is_local = True
        machine.process.side_effect = [
            [([], [])],
            [([], [])],
            [([], []), ([], [])],
        ]
        config = {"ssh_key": "/tmp/continuum-smoke/.continuum/ssh/id_rsa_continuum"}

        with mock.patch("infrastructure.infrastructure.os.path.isfile", return_value=False):
            infrastructure_module.create_keypair(config, [machine])

        mkdir_call, create_call, chmod_call = machine.process.call_args_list
        self.assertEqual(
            mkdir_call.args[1], [["mkdir", "-m", "700", "-p",
                                 "/tmp/continuum-smoke/.continuum/ssh"]]
        )
        self.assertEqual(
            create_call.args[1],
            [
                [
                    "ssh-keygen",
                    "-t",
                    "rsa",
                    "-b",
                    "4096",
                    "-f",
                    "/tmp/continuum-smoke/.continuum/ssh/id_rsa_continuum",
                    "-N",
                    "",
                    "-q",
                ],
            ],
        )
        self.assertNotIn("shell", create_call.kwargs)

        self.assertEqual(
            chmod_call.args[1],
            [
                ["chmod", "600", "/tmp/continuum-smoke/.continuum/ssh/id_rsa_continuum"],
                ["chmod", "600", "/tmp/continuum-smoke/.continuum/ssh/id_rsa_continuum.pub"],
            ],
        )

    def test_create_keypair_skips_regeneration_when_private_key_exists(self):
        machine = mock.Mock()
        machine.is_local = True
        machine.process.side_effect = [
            [([], [])],
            [([], []), ([], [])],
        ]
        config = {"ssh_key": "/tmp/continuum-smoke/.continuum/ssh/id_rsa_continuum"}

        with mock.patch("infrastructure.infrastructure.os.path.isfile", return_value=True):
            infrastructure_module.create_keypair(config, [machine])

        create_call = machine.process.call_args_list[0]
        self.assertEqual(
            create_call.args[1],
            [["mkdir", "-m", "700", "-p", "/tmp/continuum-smoke/.continuum/ssh"]],
        )

    def test_fresh_key_directory_is_private_before_generation_under_group_umask(self):
        """The real command path creates retained-trust-compatible directories under umask 002."""
        with tempfile.TemporaryDirectory() as directory:
            key = pathlib.Path(directory) / "ssh" / "id_rsa_continuum"
            config = {"ssh_key": str(key)}
            machine = mock.Mock()
            machine.is_local = True

            def process(_config, batch):
                for argv in batch:
                    if argv[0] == "ssh-keygen":
                        self.assertEqual(key.parent.stat().st_mode & 0o777, 0o700)
                    completed = subprocess.run(argv, capture_output=True, text=True, check=True)
                    yield completed.stdout.splitlines(), completed.stderr.splitlines()

            machine.process.side_effect = process
            previous = os.umask(0o002)
            try:
                infrastructure_module.create_keypair(config, [machine])
            finally:
                os.umask(previous)
            self.assertEqual(key.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertEqual(key.with_suffix(".pub").stat().st_mode & 0o777, 0o600)

    def test_create_tmp_dir_uses_base_path_workspace(self):
        with tempfile.TemporaryDirectory() as tempdir:
            repo_root = pathlib.Path(tempdir) / "repo"
            repo_root.mkdir()
            legacy_tmp = repo_root / ".tmp"
            legacy_tmp.mkdir()
            (legacy_tmp / "stale.txt").write_text("stale", encoding="utf-8")

            config = {
                "infrastructure": {
                    "base_path": str(pathlib.Path(tempdir) / "continuum_smoke"),
                },
                "base": str(repo_root),
            }

            infrastructure_module.create_tmp_dir(config, [mock.Mock()])

            self.assertEqual(
                config["tmp_dir"],
                str(pathlib.Path(tempdir) / "continuum_smoke" / ".continuum" / "tmp"),
            )
            self.assertTrue(pathlib.Path(config["tmp_dir"]).is_dir())
            self.assertTrue((legacy_tmp / "stale.txt").exists())

    def test_delete_old_content_preserves_phase_zero_lock(self):
        machine = mock.Mock()
        machine.is_local = True
        machine.process.return_value = [([], [])]
        config = {"infrastructure": {"base_path": "/tmp/continuum_smoke"}}

        infrastructure_module.delete_old_content(config, [machine])

        command = machine.process.call_args.args[1][0]
        self.assertIn("! -name experiment_lock.yaml -delete", command)

    def test_create_continuum_dir_normalizes_local_directory_modes(self):
        machine = mock.Mock()
        machine.is_local = True
        machine.process.return_value = [([], [])]
        config = {
            "infrastructure": {
                "base_path": "/tmp/continuum_smoke",
                "wireless_network_preset": "",
            },
            "base": "/tmp/repo",
            "username": "continuum-smoke",
        }

        infrastructure_module.create_continuum_dir(config, [machine])

        machine.process.assert_called_once()
        command = machine.process.call_args.args[1][0]
        self.assertIn("mkdir -p /tmp/continuum_smoke/.continuum", command)
        self.assertIn("mkdir -p /tmp/continuum_smoke/.continuum/images", command)
        self.assertIn("chmod 755 /tmp/continuum_smoke/.continuum", command)
        self.assertIn("chmod 755 /tmp/continuum_smoke/.continuum/images", command)
        self.assertIn("setfacl -m u:continuum-smoke:rwx,g:kvm:rwx /tmp/continuum_smoke/.continuum/images >/dev/null 2>&1 || true", command)
        self.assertIn("setfacl -d -m u:continuum-smoke:rwx,g:kvm:rwx /tmp/continuum_smoke/.continuum/images >/dev/null 2>&1 || true", command)

    def test_create_continuum_dir_does_not_fetch_mahimahi_for_mahimahi_preset(self):
        machine = mock.Mock()
        machine.is_local = True
        machine.process.return_value = [([], [])]
        config = {
            "infrastructure": {
                "base_path": "/tmp/continuum_smoke",
                "wireless_network_preset": "4g_us_verizon_mahimahi",
            },
            "base": "/tmp/repo",
            "username": "continuum-smoke",
        }

        infrastructure_module.create_continuum_dir(config, [machine])

        machine.process.assert_called_once()
        commands = machine.process.call_args.args[1]
        self.assertEqual(len(commands), 1)
        joined = "\n".join(commands)
        self.assertNotIn("git clone", joined)
        self.assertNotIn("rsync", joined)
        self.assertNotIn("/tmp/repo/mahimahi", joined)
