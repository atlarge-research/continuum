"""Offline lifecycle tests for the run-owned registry."""

import json
import os
import shutil
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from infrastructure import owned_registry as registry


TOKEN = "a" * 32
CID = "b" * 64
PORT = 15243
LOCATION = "/v2/continuum-probe/blobs/uploads/abcd?_state=token"
INDEX = "sha256:fb9c9aef62af3955f6014613456551c92e88a67dcf1fc51f5f91bcbd1832813f"
LEAF = "sha256:33c69a810cc314b55c9e1e218ab9eb1b39034b28b023234854f093a207a87154"
CONFIG = "sha256:9363667f8aecb904d1f10cef4ca936f6507d25f0a50b103b55f78d336dbabe57"
SOURCE = "docker.io/library/registry@" + LEAF


class OwnedRegistryTests(unittest.TestCase):
    """Exercise actual ownership decisions with fake daemon and HTTP boundaries."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.commands = []
        self.requests = []
        self.foreign = False
        self.create_error = None
        self.start_error = None
        self.bad_header = False
        self.bad_location = False
        self.image_id = LEAF
        self.runtime_image_id = None
        self.repo_digest = LEAF
        self.runtime_manifest = None
        self.absent_lists = 0
        self.stop_error = None
        self.before_create = True
        self.created = False
        self.running = False
        for name, replacement in (("_docker", self._docker), ("_http", self._connection),
                                  ("_assert_port_available", mock.Mock())):
            patch = mock.patch.object(registry, name, side_effect=replacement)
            patch.start()
            self.addCleanup(patch.stop)

    def _docker(self, arguments, *, timeout=30):
        self.assertGreater(timeout, 0)
        self.commands.append(arguments)
        command = tuple(arguments[:2])
        if command == ("image", "inspect"):
            return json.dumps([{
                "Id": self.image_id, "RepoDigests": ["registry@" + self.repo_digest],
                "Os": "linux", "Architecture": "amd64",
            }]).encode()
        if command == ("container", "create"):
            self.before_create = False
            self.created = True
            if self.create_error:
                raise self.create_error
            Path(arguments[arguments.index("--cidfile") + 1]).write_text(CID)
            return (CID + "\n").encode()
        if command == ("container", "ls"):
            if self.absent_lists:
                self.absent_lists -= 1
                return b""
            return (CID + "\n").encode() if self.created else b""
        if command == ("container", "inspect"):
            if not self.created:
                raise RuntimeError("absent")
            return json.dumps([self._inspection()]).encode()
        if command == ("container", "start"):
            if self.start_error:
                raise self.start_error
            self.running = True
        if command == ("container", "stop"):
            if self.stop_error:
                raise self.stop_error
            self.running = False
        if command == ("container", "rm"):
            self.created = False
        return b""

    def _inspection(self):
        command = next(args for args in self.commands if args[:2] == ["container", "create"])
        labels = dict(arg.split("=", 1) for option, arg in zip(command, command[1:])
                      if option == "--label")
        if self.foreign:
            labels["continuum.registry.run"] = "foreign"
        mounts = []
        for option, spec in zip(command, command[1:]):
            if option != "--mount":
                continue
            attrs = dict(piece.split("=", 1) for piece in spec.split(",") if "=" in piece)
            mounts.append({
                "Type": "bind", "Source": attrs["src"], "Destination": attrs["dst"],
                "RW": "readonly" not in spec.split(","),
            })
        return {
            "Id": CID, "Name": "/" + command[command.index("--name") + 1],
            "Image": self.runtime_image_id or self.image_id, "Mounts": mounts,
            "ImageManifestDescriptor": self.runtime_manifest,
            "Config": {
                "Labels": labels, "User": f"{os.getuid()}:{os.getgid()}",
                "Image": SOURCE, "Entrypoint": ["/bin/registry"],
                "Cmd": ["serve", "/continuum-registry.json"],
                "Env": ["OTEL_TRACES_EXPORTER=none"],
            },
            "HostConfig": {
                "NetworkMode": "host", "ReadonlyRootfs": True, "Privileged": False,
                "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"],
                "PortBindings": {}, "RestartPolicy": {"Name": "no"},
            },
            "State": {"Running": self.running},
        }

    def _connection(self, port):
        self.assertEqual(port, PORT)
        return nullcontext(self._http)

    def _http(self, method, path):
        self.requests.append((method, path))
        config = json.loads((self.root / "registry" / "registry.json").read_text())
        nonce = config["http"]["headers"][registry.RUN_HEADER][0]
        headers = [(registry.RUN_HEADER, "foreign" if self.bad_header else nonce)]
        if method == "POST":
            headers.append(("Location", "http://elsewhere.invalid/upload" if self.bad_location
                            else LOCATION))
        return {"GET": 200, "POST": 202, "DELETE": 204}[method], headers

    def test_proves_listener_and_cleans_exact_container(self):
        """Only an exact image, run, mounts and nonce can yield an owned binding."""
        with registry.owned_registry(self.root, TOKEN, PORT) as binding:
            self.assertEqual(binding.daemon_id, CID)
            self.assertEqual(binding.loopback, f"127.0.0.1:{PORT}")
            self.assertEqual(binding.guest_authority, binding.loopback)
            config = json.loads((self.root / "registry" / "registry.json").read_text())
            self.assertEqual(
                config["http"]["headers"][registry.RUN_HEADER], [binding.listener_nonce],
            )
            self.assertEqual(config["http"]["addr"], binding.loopback)
            self.assertTrue(config["http"]["relativeurls"])
            self.assertTrue(config["storage"]["redirect"]["disable"])
            self.assertEqual(config["storage"]["filesystem"]["rootdirectory"], "/var/lib/registry")
            self.assertEqual(self.requests, [
                ("GET", "/v2/"), ("POST", "/v2/continuum-probe/blobs/uploads/"),
                ("DELETE", LOCATION),
            ])
            self.assertTrue(self.running)
        self.assertFalse(self.created)
        self.assertIn(["image", "inspect", SOURCE], self.commands)
        create = next(args for args in self.commands if args[:2] == ["container", "create"])
        self.assertEqual(create[-3:], [SOURCE, "serve", "/continuum-registry.json"])
        self.assertIn(["container", "stop", "--time", "5", CID], self.commands)
        self.assertIn(["container", "rm", CID], self.commands)
        self.assertTrue((self.root / "registry" / "registry.json").is_file())

    def test_mismatched_image_fails_before_creation(self):
        """An exact cached manifest alone does not establish the runtime image ID."""
        self.image_id = INDEX
        with self.assertRaisesRegex(ValueError, "image"):
            with registry.owned_registry(self.root, TOKEN, PORT):
                self.fail("Untrusted image")
        self.assertTrue(self.before_create)

    def test_accepts_exact_classic_config_id_and_matching_runtime_leaf(self):
        """Classic config IDs and descriptor-backed IDs are separate trusted cases."""
        self.image_id = CONFIG
        self.runtime_manifest = {
            "digest": LEAF, "platform": {"os": "linux", "architecture": "amd64"},
        }
        with registry.owned_registry(self.root, TOKEN, PORT) as binding:
            self.assertEqual(binding.daemon_id, CID)

    def test_runtime_cannot_switch_between_otherwise_admissible_image_ids(self):
        """The running container must use the particular locally admitted image ID."""
        self.runtime_image_id = CONFIG
        with self.assertLogs(registry.__name__, level="WARNING"):
            with self.assertRaisesRegex(ValueError, "image|identity"):
                with registry.owned_registry(self.root, TOKEN, PORT):
                    self.fail("Runtime image changed")
        self.assertNotIn(["container", "rm", CID], self.commands)

    def test_runtime_manifest_descriptor_cannot_substitute_the_index(self):
        """A runtime descriptor, when available, has to identify the exact leaf."""
        self.runtime_manifest = {"digest": INDEX}
        with self.assertLogs(registry.__name__, level="WARNING"):
            with self.assertRaisesRegex(ValueError, "manifest"):
                with registry.owned_registry(self.root, TOKEN, PORT):
                    self.fail("Wrong runtime manifest")
        self.assertNotIn(["container", "rm", CID], self.commands)

    def test_repo_digest_must_name_the_exact_leaf(self):
        """A locally cached index is not a substitute for an admitted leaf RepoDigest."""
        self.repo_digest = INDEX
        with self.assertRaisesRegex(ValueError, "image"):
            with registry.owned_registry(self.root, TOKEN, PORT):
                self.fail("Wrong RepoDigest")
        self.assertTrue(self.before_create)

    def test_partial_create_and_start_cleanup_preserve_primary_error(self):
        """Recover a proven creation without a cidfile and preserve startup failures."""
        self.create_error = RuntimeError("original create error")
        self.absent_lists = 2
        with self.assertRaisesRegex(RuntimeError, "original create"):
            with registry.owned_registry(self.root, TOKEN, PORT):
                self.fail("Partial creation")
        self.assertFalse(self.created)
        self.assertIn(["container", "rm", CID], self.commands)
        self.assertEqual(
            sum(args[:2] == ["container", "ls"] for args in self.commands), 3,
        )

    def test_foreign_collision_is_never_removed(self):
        """A matching name with different ownership evidence is protected."""
        self.create_error = RuntimeError("original collision")
        self.foreign = True
        with self.assertRaisesRegex(RuntimeError, "original collision"):
            with registry.owned_registry(self.root, TOKEN, PORT):
                self.fail("Foreign creation")
        self.assertTrue(self.created)
        self.assertNotIn(["container", "rm", CID], self.commands)
        self.assertEqual(
            sum(args[:2] == ["container", "ls"] for args in self.commands), 1,
        )

    def test_reconciliation_timeout_retains_recovery_evidence_and_primary_failure(self):
        """Bound repeated absence and report the exact attempted name for recovery."""
        self.create_error = RuntimeError("original ambiguous create")
        self.absent_lists = 2
        with mock.patch.object(registry.time, "monotonic", side_effect=[0, 0, 4]):
            with mock.patch.object(registry.time, "sleep"):
                with self.assertLogs(registry.__name__, level="WARNING") as log:
                    with self.assertRaisesRegex(RuntimeError, "original ambiguous create"):
                        with registry.owned_registry(self.root, TOKEN, PORT):
                            self.fail("Ambiguous creation")
        self.assertIn(f"continuum-registry-{TOKEN}", log.output[0])
        self.assertIn(str(self.root / "registry"), log.output[0])
        self.assertFalse(any(args[:2] == ["container", "rm"] for args in self.commands))

    def test_wrong_nonce_or_off_host_upload_cannot_be_admitted(self):
        """Never follow an off-host Location and tear down the exact owned container."""
        self.bad_location = True
        with self.assertRaisesRegex(RuntimeError, "Location"):
            with registry.owned_registry(self.root, TOKEN, PORT):
                self.fail("Redirect is not owned")
        self.assertEqual(len(self.requests), 2)
        self.assertFalse(self.created)

    def test_failure_during_start_removes_only_proven_container(self):
        """A known stopped container can be removed after Docker start errors."""
        self.start_error = RuntimeError("original start error")
        with self.assertRaisesRegex(RuntimeError, "original start"):
            with registry.owned_registry(self.root, TOKEN, PORT):
                self.fail("Failed start")
        self.assertFalse(self.created)

    def test_cleanup_failure_preserves_error_from_run_body(self):
        """A cleanup failure cannot mask the primary run error or force removal."""
        self.stop_error = RuntimeError("stop failed")
        with self.assertLogs(registry.__name__, level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "primary run error"):
                with registry.owned_registry(self.root, TOKEN, PORT):
                    raise RuntimeError("primary run error")
        self.assertTrue(self.created)
        self.assertNotIn(["container", "rm", CID], self.commands)

    def test_wrong_listener_identity_never_triggers_upload(self):
        """An unrelated HTTP server on the selected port cannot satisfy readiness."""
        self.bad_header = True
        with self.assertRaisesRegex(RuntimeError, "identity"):
            with registry.owned_registry(self.root, TOKEN, PORT):
                self.fail("Wrong listener")
        self.assertEqual(self.requests, [("GET", "/v2/")])
        self.assertFalse(self.created)

    def test_mount_csv_and_control_characters_are_rejected(self):
        """Docker mount arguments cannot be extended using CSV or control characters."""
        for name in ("comma,field", 'quote"field', "newline\nfield"):
            child = self.root / name
            child.mkdir(mode=0o700)
            with self.subTest(name=name), self.assertRaises(ValueError):
                with registry.owned_registry(child, TOKEN, PORT):
                    self.fail("Unsafe mount")
        self.assertEqual(self.commands, [])


class LocalDockerTransportTests(unittest.TestCase):
    """Confirm Docker commands ignore ambient context and authentication settings."""

    def test_docker_socket_is_explicit_and_environment_is_empty(self):
        """All Docker operations go to the existing local Unix daemon."""
        # pylint: disable=protected-access
        with mock.patch.object(registry, "_capture", return_value=b"ok") as capture:
            self.assertEqual(registry._docker(["image", "inspect", "fixture"]), b"ok")
        argv, env, _deadline, _limit = capture.call_args.args
        self.assertEqual(argv[:3], ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"])
        self.assertEqual(argv[3], "--config")
        self.assertEqual(env, {})

    def test_listener_probe_never_reconnects_after_identity_check(self):
        """Upload and cancel cannot silently reconnect to a different local listener."""
        # pylint: disable=protected-access
        with mock.patch.object(registry.http.client, "HTTPConnection") as connection_type:
            connection = connection_type.return_value
            response = connection.getresponse.return_value
            response.read.return_value = b""
            response.isclosed.return_value = True
            response.status = 200
            response.getheaders.return_value = [(registry.RUN_HEADER, "nonce")]
            with registry._http(PORT) as request:
                self.assertEqual(request("GET", "/v2/")[0], 200)
                self.assertFalse(connection.auto_open)
                self.assertEqual(request("POST", "/v2/continuum-probe/blobs/uploads/")[0], 200)
            connection.connect.assert_called_once_with()
            connection.close.assert_called_once_with()
