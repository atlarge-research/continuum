"""System libvirt ownership and teardown regressions."""

from pathlib import PurePosixPath
import unittest
from unittest import mock
from xml.etree import ElementTree

from infrastructure.machine import Machine
from infrastructure.qemu import qemu


OWN = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
ROOT = "/slot"
IMAGES = "/slot/.continuum/images"


def _domain(uuid, name, root=IMAGES):
    return (
        f"<domain><name>{name}</name><uuid>{uuid}</uuid><devices>"
        f'<disk type="file" device="disk"><source file="{root}/{name}.qcow2"/>'
        '<target dev="vda"/></disk>'
        f'<disk type="file" device="disk"><source file="{root}/user_data_{name}.img"/>'
        '<target dev="vdb"/></disk></devices></domain>'
    )


class QemuCleanupTests(unittest.TestCase):
    def test_remote_binding_resolves_alias_on_owner_and_rejects_redirected_disks(self):
        config = {'username': 'alice', 'infrastructure': {'base_path': '/logical/run'},
                  'qemu_owner_roots': {'alice@worker': '/actual/run'}}
        owner = Machine('alice@worker', False)
        owner.cloud_names = ['cloud0_alice']
        domain = ElementTree.fromstring(_domain(OWN, 'cloud0_alice',
                                               '/logical/run/.continuum/images'))

        def resolved(_config, argv, **kwargs):
            self.assertEqual(kwargs['timeout_seconds'], 30)
            self.assertEqual(argv[:3], ['/usr/bin/realpath', '-m', '--'])
            return [[[path.replace('/logical/', '/actual/') for path in argv[3:]], []]]

        with (mock.patch.object(qemu, '_domain_xml', return_value=domain),
              mock.patch.object(owner, 'process_on_owner', side_effect=resolved),
              mock.patch.object(qemu.os.path, 'realpath', side_effect=AssertionError(
                  'foreign paths must not be resolved locally'))):
            bound = qemu._inspect_local_domain(config, owner, OWN, {OWN})
            self.assertEqual(bound.owner_id, owner.name)
            self.assertTrue(all(path.startswith('/logical/') for path in bound.disks))
            config['qemu_owner_roots'][owner.name] = '/wrong/run'
            with self.assertRaisesRegex(RuntimeError, 'Protected'):
                qemu._inspect_local_domain(config, owner, OWN, {OWN})

    def setUp(self):
        self.config = {"username": "alice", "infrastructure": {"base_path": ROOT}}
        self.owner = Machine("alice@worker.local", False)
        self.owner.cloud_names = ["cloud0_alice"]
        self.config["qemu_owner_roots"] = {self.owner.name: ROOT}

    def _inventory(
        self, domains, *, inactive=None, destroy_error=None, retain=False, foreign_roots=(),
        unreadable_roots=(),
    ):
        persistent = inactive or {}

        def process(_config, argv, **_kwargs):
            if argv[0] in ("realpath", "/usr/bin/realpath"):
                return [[list(map(str, map(PurePosixPath, argv[3:]))), []]]
            if argv == ["id", "-u"]:
                return [[["1004"], []]]
            if argv[:2] == ["sh", "-c"]:
                uids = {path: "1002" for path in foreign_roots}
                uids.update({path: "?" for path in unreadable_roots})
                return [[[uids.get(path, "1004") for path in argv[4:]], []]]
            self.assertEqual(argv[:3], ["virsh", "--connect", "qemu:///system"])
            operation, *args = argv[3:]
            if operation == "domcapabilities":
                self.assertEqual(args, ["--virttype", "kvm"])
                return [[["<domainCapabilities><domain>kvm</domain>"
                          "<vcpu max='8'/></domainCapabilities>"], []]]
            if operation == "list":
                return [[[uuid for uuid in domains if "--transient" not in args
                          or uuid not in persistent], []]]
            if operation == "dumpxml":
                view = persistent if "--inactive" in args else domains
                return [[[view[args[-1]]], []]]
            if operation == "destroy":
                if destroy_error:
                    return [[[], [destroy_error]]]
                if not retain:
                    del domains[args[0]]
                return [[[], []]]
            self.fail(f"Unexpected libvirt command: {argv}")
        return mock.patch.object(self.owner, "process_on_owner", side_effect=process)

    def _inspect(self):
        return qemu.inspect_fresh_start(self.config, self.owner, required_vcpus=1)

    def test_startup_refuses_same_account_guests_in_current_and_other_workspaces(self):
        """Neither a workspace change nor a different launcher permits reclaim."""
        for name, root in (
            ("cloud0_alice", IMAGES),
            ("cloud0_alice", "/old/.continuum/images"),
            ("edge3_previous_launcher", "/old/.continuum/images"),
        ):
            with self.subTest(name=name, root=root):
                domains = {OWN: _domain(OWN, name, root)}
                with self._inventory(domains) as process:
                    with self.assertRaisesRegex(RuntimeError, f"same-account.*{name} .*{OWN}"):
                        self._inspect()
                self.assertIn(OWN, domains)
                self.assertFalse(any("destroy" in c.args[1] for c in process.call_args_list))

    def test_startup_fails_before_destroy_on_protected_planned_name(self):
        domains = {OTHER: _domain(OTHER, "cloud0_alice", "/another/.continuum/images")}
        with (
            self._inventory(domains, foreign_roots=["/another/.continuum"]) as process,
            self.assertRaisesRegex(RuntimeError, "Protected.*cloud0_alice"),
        ):
            self._inspect()
        self.assertFalse(any("destroy" in c.args[1] for c in process.call_args_list))

    def test_startup_preserves_a_pair_redirected_to_another_workspace(self):
        domains = {OTHER: _domain(OTHER, "edge3_alice", "/old/.continuum/images")}
        with self._inventory(domains) as process:
            original = process.side_effect

            def resolve(_config, argv, **kwargs):
                if argv[0] == "realpath":
                    return [[[path.replace("/old/", "/elsewhere/") if path.endswith(
                        (".qcow2", ".img")
                    ) else path for path in argv[3:]], []]]
                return original(_config, argv, **kwargs)

            process.side_effect = resolve
            self.assertEqual(self._inspect(), {OTHER})
        self.assertIn(OTHER, domains)

    def test_startup_keeps_foreign_and_unreadable_workspaces_in_the_baseline(self):
        """Every observed UUID is excluded from subsequent binding."""
        domains = {
            OWN: _domain(OWN, "cloud0_alice2", "/another/.continuum/images"),
            OTHER: _domain(OTHER, "edge3_other", "/private/.continuum/images"),
        }
        with self._inventory(domains, foreign_roots=["/another/.continuum"],
                             unreadable_roots=["/private/.continuum"]):
            self.assertEqual(self._inspect(), frozenset({OWN, OTHER}))
        self.assertEqual(set(domains), {OWN, OTHER})

    def test_startup_preserves_a_workspace_redirected_into_another_base(self):
        domains = {OTHER: _domain(OTHER, "edge3_alice", "/old/.continuum/images")}
        with self._inventory(domains) as process:
            original = process.side_effect

            def resolve(_config, argv, **kwargs):
                if argv[0] == "realpath":
                    return [[[path.replace("/old/", "/elsewhere/") for path in argv[3:]], []]]
                return original(_config, argv, **kwargs)

            process.side_effect = resolve
            self.assertEqual(self._inspect(), {OTHER})
        self.assertIn(OTHER, domains)

    def test_final_teardown_checks_command_and_confirms_only_bound_uuid_gone(self):
        """A successful destroy command alone does not establish teardown."""
        for error, retain, message in (
            ("Permission denied", True, "Permission denied"),
            (None, True, f"Bound QEMU domains remain.*{OWN}"),
            (None, False, None),
        ):
            with self.subTest(error=error, retain=retain):
                domains = {OWN: _domain(OWN, "cloud0_alice"), OTHER: _domain(OTHER, "edge0_alice")}
                with (
                    self._inventory(domains, destroy_error=error, retain=retain) as process,
                    mock.patch.object(self.owner, "process", side_effect=AssertionError),
                ):
                    bound, problems = qemu.bind_new_domains(self.config, self.owner, {OTHER})
                    self.assertEqual(problems, ())
                    self.assertEqual([domain.uuid for domain in bound], [OWN])
                    if message:
                        with self.assertRaisesRegex(RuntimeError, message):
                            qemu.destroy_bound_domains(self.config, self.owner, bound)
                    else:
                        qemu.destroy_bound_domains(self.config, self.owner, bound)
                destroy = [c.args[1] for c in process.call_args_list if "destroy" in c.args[1]]
                self.assertEqual(
                    destroy, [["virsh", "--connect", "qemu:///system", "destroy", OWN]],
                )
                self.assertEqual(set(domains), {OWN, OTHER} if retain else {OTHER})

    def test_persistent_definition_in_workspace_blocks_startup(self):
        domains = {OTHER: _domain(OTHER, "unrelated", "/external/images")}
        with (
            self._inventory(domains, inactive={OTHER: _domain(OTHER, "unrelated")}) as process,
            self.assertRaisesRegex(RuntimeError, "Protected.*unrelated"),
        ):
            self._inspect()
        self.assertTrue(any("--inactive" in c.args[1] for c in process.call_args_list))
        self.assertFalse(any("destroy" in c.args[1] for c in process.call_args_list))

    def test_owner_resolves_dotdot_after_the_symlink_component(self):
        self.config["infrastructure"]["base_path"] = "/slot/link/../run"
        raw_root = "/slot/link/../run/.continuum/images"
        canonical = "/other/run/.continuum/images"
        domains = {OTHER: _domain(OTHER, "cloud0_alice", "/slot/run/.continuum/images")}
        with self._inventory(domains, foreign_roots=["/slot/run/.continuum"]) as process:
            original = process.side_effect

            def resolve(_config, argv, **kwargs):
                if argv[0] == "realpath":
                    self.assertEqual(argv[4], raw_root)
                    return [[["/other/run", canonical, *argv[5:]], []]]
                return original(_config, argv, **kwargs)

            process.side_effect = resolve
            with self.assertRaisesRegex(RuntimeError, "Protected.*cloud0_alice"):
                self._inspect()
        self.assertFalse(any("destroy" in c.args[1] for c in process.call_args_list))

    def test_symlinked_image_directory_does_not_authorize_another_base(self):
        domains = {OTHER: _domain(OTHER, "cloud0_alice", "/another/.continuum/images")}
        with self._inventory(domains) as process:
            original = process.side_effect

            def resolve(_config, argv, **kwargs):
                if argv[0] == "realpath":
                    return [[[ROOT, "/another/.continuum/images", *argv[5:]], []]]
                return original(_config, argv, **kwargs)

            process.side_effect = resolve
            with self.assertRaisesRegex(RuntimeError, "resolves outside"):
                self._inspect()
        self.assertFalse(any("destroy" in c.args[1] for c in process.call_args_list))

    def test_protected_storage_volume_reference_blocks_startup(self):
        domains = {
            OTHER: _domain(OTHER, "unrelated").replace(
                f'file="{IMAGES}/unrelated.qcow2"', 'pool="test" volume="another"',
            ).replace(f'{IMAGES}/user_data_unrelated.img', '/external/seed.img')
        }
        with self._inventory(domains) as process:
            original = process.side_effect

            def resolve(_config, argv, **kwargs):
                if "vol-path" in argv:
                    self.assertEqual(argv[-2:], ["--pool=test", "--vol=another"])
                    return [[[f"{IMAGES}/cloud_data.qcow2"], []]]
                return original(_config, argv, **kwargs)

            process.side_effect = resolve
            with self.assertRaisesRegex(RuntimeError, "Protected.*unrelated"):
                self._inspect()
        self.assertFalse(any("destroy" in c.args[1] for c in process.call_args_list))

    def test_protected_domain_backing_store_blocks_cache_reuse(self):
        other_root = '/external/images'
        xml = _domain(OTHER, 'unrelated', other_root).replace(
            '<target dev="vda"/>', f'<backingStore type="file"><source '
            f'file="{IMAGES}/base0_alice.qcow2"/></backingStore><target dev="vda"/>',
        )
        with self._inventory({OTHER: xml}) as process:
            with self.assertRaisesRegex(RuntimeError, 'Protected.*unrelated'):
                self._inspect()
        self.assertFalse(any('destroy' in call.args[1] for call in process.call_args_list))
