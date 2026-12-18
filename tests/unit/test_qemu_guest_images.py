"""Finite QEMU guest source identity without downloading an image."""

# pylint: disable=protected-access

from dataclasses import replace
from pathlib import Path
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from infrastructure.machine import Machine
from input.configuration.provider_schema_validation import validate_provider
from input.configuration.runtime_receipt import canonical_json
from modules.infrastructure.qemu.guest_images import guest_image
from modules.infrastructure.qemu.descriptor import DESCRIPTOR
from modules.infrastructure.qemu import runtime
from modules.infrastructure.qemu.placement import HostCapacity
from modules import pilot_execution
from tests.unit.pilot_fixtures import successful_play
from tests.unit.test_qemu_runtime import _experiment


class QemuGuestImagesTests(unittest.TestCase):
    """Bind explicit release selection while retaining omitted Focal defaults."""

    def test_default_provider_bytes_do_not_gain_a_guest_release_field(self):
        """Omitted selection keeps the historical Focal source and public representation."""
        options = DESCRIPTOR.resolve_options({}, Path("case.yml"), "provider.config")
        self.assertNotIn("guest_release", options)
        self.assertEqual(guest_image().qcow2_name, "ubuntu2004.qcow2")

    def test_jammy_selection_is_exact_and_not_an_arbitrary_image_url(self):
        """New release inputs select one pinned source rather than a URL override."""
        source = guest_image("22.04")
        self.assertEqual(source.source_url,
                         "https://cloud-images.ubuntu.com/releases/jammy/release-20261020/"
                         "ubuntu-22.04-server-cloudimg-amd64.img")
        self.assertEqual(source.sha256,
                         "2099e63da0b822ef8e05e3d596c1b402eaaae658fc08ab919cb8495bfcdc488b")
        self.assertEqual(source.qcow2_name, "ubuntu2204-20261020.qcow2")
        for value in (22.04, True, "24.04", "jammy", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                DESCRIPTOR.resolve_options({"guest_release": value}, "case", "provider.config")
        with self.assertRaisesRegex(ValueError, "only supported by QEMU"):
            validate_provider({"name": "gcp", "config": {"guest_release": "22.04"}},
                              Path("case.yml"), "provider")

    def test_jammy_plan_binds_source_and_python_cache_identity(self):
        """Base cache metadata binds the selected image and bootstrap target."""
        experiment = _experiment(Path("/private/jammy-allocation"))
        experiment = replace(experiment, provider=replace(experiment.provider, config={
            **experiment.provider.config, "guest_release": "22.04",
        }))
        launch = runtime.plan(
            experiment, (HostCapacity("local", tuple(range(8))),),
            repo_root=Path(__file__).resolve().parents[2], username="operator", base_recipes={},
        )
        self.assertEqual(launch.config["infrastructure"]["guest_release"], "22.04")
        recipe = launch.config["qemu_base_recipes"][launch.owner.base_names[0]]
        self.assertEqual(recipe.variables["continuum_guest_python_guest_release"], "22.04")
        metadata = runtime.qemu._expected_base_image_metadata(
            launch.config, (launch.owner,), launch.owner.base_names[0], timezone="Etc/UTC",
        )
        self.assertEqual(metadata["base_recipe_inputs"]["guest_image"]["sha256"],
                         guest_image("22.04").sha256)

    def test_selected_release_reaches_base_and_workload_python_targets(self):
        """The coordinator obtains release authority from its launch/deployment, not a proof."""
        experiment = _experiment(Path("/private/jammy-allocation"))
        experiment = replace(experiment, provider=replace(experiment.provider, config={
            **experiment.provider.config, "guest_release": "22.04",
        }))
        launch = runtime.plan(
            experiment, (HostCapacity("local", tuple(range(8))),),
            repo_root=Path(__file__).resolve().parents[2], username="operator", base_recipes={},
        )
        observed = []

        def install(_bundle, target, *_args, **_kwargs):
            observed.append(target)
            return SimpleNamespace(ansible_interpreter="/reviewed/python")

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            pilot_execution, "_python_installation", side_effect=install,
        ), patch.object(pilot_execution, "AnsibleRunner") as runner:
            runner.return_value.run_scoped_playbook.return_value = successful_play()
            name, = launch.owner.base_names
            base = pilot_execution._base_installer(launch, Path(temporary), None, Mock())
            base(launch.owner, name, launch.owner.base_ips[0],
                 launch.config["qemu_base_recipes"][name])
            deployment = SimpleNamespace(
                bindings=(SimpleNamespace(vm_id=1, name="cloud1_operator", ip="192.168.100.2"),),
                ssh_key=Path("/private/key"), known_hosts=Path("/private/known_hosts"),
                guest_release="22.04",
            )
            pilot_execution._workload_python(None, deployment, Path(temporary), Mock())
        self.assertEqual([target.guest_release for target in observed], ["22.04", "22.04"])

    def test_jammy_os_cache_requires_exact_source_receipt_and_converted_bytes(self):
        """A Focal cache, missing marker or tampered converted image cannot be adopted."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            images = root / ".continuum/images"
            images.mkdir(parents=True)
            (images / "ubuntu2004.qcow2").write_bytes(b"preserve Focal")
            image = guest_image("22.04")
            converted = images / image.qcow2_name
            marker = images / (image.qcow2_name + ".source.json")
            config = {"infrastructure": {"base_path": str(root), "guest_release": "22.04"}}
            owner, runner = Machine("local", True), Mock()
            runner.run_playbook.side_effect = lambda *_a, **_k: converted.write_bytes(b"Jammy")
            runtime.qemu.os_image(config, (owner,), runner=runner)
            self.assertEqual(json.loads(marker.read_bytes())["source"], image.identity())
            runtime.qemu.os_image(config, (owner,), runner=runner)
            self.assertEqual(runner.run_playbook.call_count, 1)
            ready = marker.read_bytes()
            damaged = json.loads(ready)
            damaged["source"] = guest_image().identity()
            marker.write_bytes(canonical_json(damaged) + b"\n")
            with self.assertRaisesRegex(ValueError, "source.*identity"):
                runtime.qemu.os_image(config, (owner,), runner=runner)
            marker.write_bytes(ready)
            converted.write_bytes(b"changed bytes")
            with self.assertRaisesRegex(ValueError, "source.*identity"):
                runtime.qemu.os_image(config, (owner,), runner=runner)
            marker.unlink()
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                runtime.qemu.os_image(config, (owner,), runner=runner)
            self.assertEqual((images / "ubuntu2004.qcow2").read_bytes(), b"preserve Focal")
            self.assertEqual(runner.run_playbook.call_count, 1)

    def test_stale_jammy_resize_marker_is_not_a_fresh_source_slot(self):
        """A partial prior preparation cannot suppress resizing of a newly converted image."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            images = root / ".continuum/images"
            images.mkdir(parents=True)
            marker = images / ".ubuntu2204-20261020.qcow2_resized"
            marker.write_bytes(b"")
            config = {"infrastructure": {"base_path": str(root), "guest_release": "22.04"}}
            runner = Mock()
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                runtime.qemu.os_image(config, (Machine("local", True),), runner=runner)
            runner.run_playbook.assert_not_called()
            self.assertTrue(marker.exists())
