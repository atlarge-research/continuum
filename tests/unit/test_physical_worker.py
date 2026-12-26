"""Regressions for physical-worker identity and transport."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import os
import pwd
import shutil
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

from infrastructure import machine as machine_module
from infrastructure.machine import Machine, make_machine_objects
from infrastructure.qemu import qemu
from modules.infrastructure.qemu import host_transport, runtime
from modules.infrastructure.qemu.placement import HostCapacity
from tests.unit.test_qemu_guest_identity import _config, _placement
from tests.unit.test_qemu_runtime import _experiment


class PhysicalWorkerTests(unittest.TestCase):
    def test_remote_only_start_keeps_client_key_local_and_stops_on_failed_seed_transfer(self):
        """Generate real seeds, inspect both transfers and fail before VM launch."""
        with tempfile.TemporaryDirectory() as root:
            key = Path(root) / "ssh" / "id_rsa_continuum"
            config = _config()
            config["infrastructure"]["base_path"] = root
            config.update(
                base=root, tmp_dir=root, ssh_key=str(key), ssh_pinned_host_keys=True,
                ssh_known_hosts_file=str(key.parent / "known_hosts"),
                domains={"run": {"targets": ["infrastructure"]}, "software": {
                    "modules": [{"id": "none", "type": "none", "config": {}}],
                }},
            )
            workers = [Machine("operator@" + host, False) for host in ("one", "two")]
            placements = [_placement(i, owner.name) for i, owner in enumerate(workers, 1)]
            guests = qemu.set_placement_ip_names(config, workers, placements)
            config["prefetch_image_requirements"] = []
            config["qemu_base_recipes"] = {
                name: qemu.BaseRecipe((), {}) for worker in workers for name in worker.base_names
            }
            workers[0].copy_to_worker = mock.Mock(return_value=([], []))
            workers[1].copy_to_worker = mock.Mock(return_value=([], ["connection closed"]))
            with (
                mock.patch.object(qemu, "ansible"),
                mock.patch.object(Machine, "process", side_effect=AssertionError),
                mock.patch.object(qemu, "start_vms") as launch,
                self.assertRaises(SystemExit),
            ):
                qemu.start(config, workers, guests=guests, fresh_workspace=True,
                           bridge_gateway=("br0", "192.168.100.1"))
            launch.assert_not_called()
            # A payload line remains recognizable even when YAML indents a multiline key.
            private_line = key.read_bytes().splitlines()[1]
            public = key.with_suffix(".pub").read_text(encoding="utf-8").strip()
            for worker, guest in zip(workers, guests):
                worker.copy_to_worker.assert_called_once()
                sources = [Path(path) for path in worker.copy_to_worker.call_args.args[1]]
                self.assertTrue({key, key.with_suffix(".pub")}.isdisjoint(sources))
                self.assertFalse(any(private_line in source.read_bytes() for source in sources))
                seed = Path(root) / f"user_data_{guest.name}.yml"
                self.assertIn(seed, sources)
                data = yaml.safe_load(seed.read_bytes())
                self.assertEqual(data["users"][0]["ssh_authorized_keys"], [public])

    def test_resume_checks_physical_worker_before_guest_and_image_operations(self):
        username = pwd.getpwuid(os.geteuid()).pw_name
        worker = username + "@worker.local"
        experiment = _experiment(Path("/private/retained-worker-test"))
        experiment = replace(
            experiment,
            run=replace(experiment.run, targets=("software",), required_prior_phase="infrastructure"),
            provider=replace(experiment.provider, config={
                **experiment.provider.config,
                "external_physical_machines": [worker],
                "placement": {"1": "local", "2": worker},
            }),
        )
        capacities = (HostCapacity("local", (1, 2)),
                      HostCapacity(worker, (3, 4, 5)))
        repo = Path(__file__).resolve().parents[2]
        launch = runtime._plan_guests(experiment, capacities, repo, username)
        admission = runtime.OwnerAdmission(
            worker, 1001, "a" * 32, Path("/private/worker-root"), 64055,
        )
        phase_and_images = mock.Mock()
        with (
            mock.patch.object(runtime, "_owner_guards", return_value=nullcontext(lambda: None)),
            mock.patch.object(runtime, "_inspect_workspace_root"),
            mock.patch.object(
                runtime.host_transport, "query",
                side_effect=RuntimeError("Host key verification failed."),
            ) as worker_check,
            mock.patch.object(runtime, "_load_retained_state") as load_state,
            mock.patch.object(runtime, "_verify_guest_ssh") as guest_check,
            self.assertRaisesRegex(RuntimeError, "Host key verification failed"),
        ):
            with runtime.admit_retained(
                SimpleNamespace(experiment=experiment), capacities, repo_root=repo,
                reserved_ips=launch.workload_addresses,
                owner_admissions=(admission,),
            ):
                phase_and_images()
        self.assertEqual(worker_check.call_args.args[0].name, worker)
        self.assertEqual(worker_check.call_args.args[2], "retained")
        load_state.assert_not_called()
        guest_check.assert_not_called()
        phase_and_images.assert_not_called()

    @unittest.skipUnless(shutil.which("sftp") and Path("/usr/lib/openssh/sftp-server").is_file(),
                         "OpenSSH local SFTP harness unavailable")
    def test_sftp_paths_transfer_exact_literal_file(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'literal[1]*" name'
            source.write_text("exact", encoding="utf-8")
            source.chmod(0o600)
            (Path(root) / 'literal1other" name').write_text("wrong", encoding="utf-8")
            destination = Path(root) / 'remote \\ "dir"'
            destination.mkdir()
            owner = Machine("operator@worker.local", False)

            def local_sftp(argv, *_args):
                result = subprocess.run(
                    ["sftp", "-D", "/usr/lib/openssh/sftp-server",
                     "-b", argv[argv.index("-b") + 1], "localhost"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return [[result.stdout.splitlines(), result.stderr.splitlines()]]

            with mock.patch.object(machine_module, "_run_bounded_command", side_effect=local_sftp):
                self.assertEqual(
                    owner.copy_to_worker({}, [str(source)], str(destination) + "/"), [[], []]
                )
            self.assertEqual((destination / source.name).read_bytes(), b"exact")
            self.assertEqual((destination / source.name).stat().st_mode & 0o777, 0o600)
            self.assertEqual(len(list(destination.iterdir())), 1)

    def test_remote_launch_does_not_replay_a_disconnected_mutation(self):
        owner = Machine("operator@worker.local", False)
        owner.cloud_names = ["cloud0_operator"]
        config = {"infrastructure": {"base_path": "/run path"}}
        with (
            mock.patch.object(qemu.time, "sleep"),
            mock.patch.object(machine_module.subprocess, "Popen", side_effect=AssertionError),
            mock.patch.object(
                machine_module, "_run_bounded_command",
                return_value=[[[], ["kex_exchange_identification: Connection closed by remote host"]]],
            ) as run,
            self.assertRaisesRegex(RuntimeError, "worker.local.*Connection"),
        ):
            qemu.launch_vms(config, [owner])
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertIn("ControlPath=none", argv)
        self.assertEqual(argv[-4:], ["--connect", "qemu:///system", "create",
                                     "'/run path/.continuum/domain_cloud0_operator.xml'"])

    def test_vm_creates_bound_remote_concurrency_per_owner(self):
        local = Machine("localhost", True)
        first = Machine("operator@worker1.local", False)
        second = Machine("operator@worker2.local", False)
        owners = (local, first, second)
        config = {"infrastructure": {"base_path": "/isolated"}}
        expected = {owner.name: 6 if owner.is_local else 4 for owner in owners}
        active = dict.fromkeys(expected, 0)
        reached, excessive, release = (threading.Event() for _ in range(3))
        lock = threading.Lock()

        def create(owner, _config, argv, *, timeout_seconds):
            self.assertEqual(timeout_seconds, 120)
            self.assertEqual(argv[:4], ["virsh", "--connect", "qemu:///system", "create"])
            with lock:
                active[owner.name] += 1
                if active[owner.name] > expected[owner.name]:
                    excessive.set()
                if all(active[name] >= minimum for name, minimum in expected.items()):
                    reached.set()
            self.assertTrue(release.wait(5))
            with lock:
                active[owner.name] -= 1
            return [(["Domain created"], [])]

        for owner in owners:
            owner.cloud_names = [f"vm{index}" for index in range(6)]
            owner.process_on_owner = mock.Mock(side_effect=(
                lambda *args, owner=owner, **kwargs: create(owner, *args, **kwargs)))
        with mock.patch.object(qemu.time, "sleep"), ThreadPoolExecutor(max_workers=1) as pool:
            invocation = pool.submit(qemu.launch_vms, config, owners)
            try:
                self.assertTrue(reached.wait(5), "each owner should start a launch batch")
                self.assertFalse(excessive.wait(0.2), "remote owner handshake fanout exceeded")
            finally:
                release.set()
            invocation.result(timeout=5)
        for owner in owners:
            self.assertEqual(owner.process_on_owner.call_count, 6)

    def test_idle_worker_rejected_before_assigning_guest_or_base_addresses(self):
        """Every configured owner must participate in the admitted placement."""
        local = Machine("local", True)
        worker = Machine("operator@worker.local", False)
        with self.assertRaisesRegex(ValueError, "only active owners"):
            qemu.set_placement_ip_names(_config(), [local, worker], [_placement(1, local.name)])
        for owner in (local, worker):
            self.assertEqual(owner.cloud_names, [])
            self.assertEqual(owner.base_ips, [])

    def test_workspace_rejects_unverified_worker_using_fresh_ssh(self):
        owner = Machine("operator@worker.local", False)
        request = {"root": "/run path"}
        for action in ("inspect", "create", "retained"):
            with (
                self.subTest(action=action),
                mock.patch.object(
                    machine_module, "_run_bounded_command",
                    return_value=[[[], ["Host key verification failed."]]],
                ) as run,
                mock.patch.object(machine_module.subprocess, "Popen", side_effect=AssertionError),
                self.assertRaisesRegex(RuntimeError, "Host key verification failed"),
            ):
                host_transport.query(owner, {}, action, request)
            argv = run.call_args.args[0]
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn("ControlPath=none", argv)
            self.assertIn(owner.name, argv)

    def test_worker_copy_keeps_strict_trust_and_rejects_batch_line_injection(self):
        owner = Machine("operator@worker.local", False)

        def run_transfer(argv, *_args):
            self.assertEqual(argv[0], "sftp")
            self.assertEqual(argv[-2:], ["--", owner.name])
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertIn("ControlPath=none", argv)
            batch = Path(argv[argv.index("-b") + 1]).read_text(encoding="utf-8")
            self.assertEqual(batch, '@put -p "/controller path/key" "/worker path/"\n')
            return [[[], ["REMOTE HOST IDENTIFICATION HAS CHANGED"]]]

        with mock.patch.object(machine_module, "_run_bounded_command", side_effect=run_transfer) as run:
            result = owner.copy_to_worker({}, ["/controller path/key"], "/worker path/")
            self.assertIn("REMOTE HOST IDENTIFICATION HAS CHANGED", result[1])
            with self.assertRaises(ValueError):
                owner.copy_to_worker({}, ["/controller/key\n!command"], "/worker/")
            run.assert_called_once()

    def test_local_is_a_controller_role_not_a_worker_name_substring(self):
        workers = ["operator@worker.local", "localuser@worker", "operator@worker"]
        config = {"infrastructure": {"external_physical_machines": workers}}
        machines = make_machine_objects(config)

        self.assertEqual([machine.name for machine in machines], ["local", *workers])
        self.assertEqual([machine.is_local for machine in machines], [True, False, False, False])

    def test_owner_command_keeps_strict_trust_and_quotes_remote_arguments(self):
        owner = Machine("operator@worker.local", False)
        with mock.patch.object(
            machine_module, "_run_bounded_command", return_value=[[[], []]]
        ) as run:
            owner.process_on_owner({}, ["mkdir", "-p", "/run path/$name"], timeout_seconds=30)
        argv, shell, _, _, timeout = run.call_args.args
        self.assertEqual(argv[0], "ssh")
        target = argv.index(owner.name)
        for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "ControlPath=none"):
            self.assertLess(argv.index(option), target)
        self.assertEqual(argv[target - 1:], ["--", owner.name, "mkdir", "-p", "'/run path/$name'"])
        self.assertFalse(shell)
        self.assertEqual(timeout, 30)
