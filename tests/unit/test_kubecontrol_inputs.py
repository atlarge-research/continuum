"""Offline kubecontrol descriptor and portable node artifact admission tests."""

# pylint: disable=missing-class-docstring,missing-function-docstring,import-outside-toplevel

import copy
import hashlib
import tempfile
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest import mock
import zlib

from projects.columbo import artifacts
from tests.unit.test_columbo_artifacts import create_candidate


class KubecontrolInputTests(unittest.TestCase):
    def descriptor(self):
        from modules.software.kubecontrol import descriptor
        return descriptor

    def options(self):
        from modules.software.kubernetes.runtime_assets import KUBE_IMAGE_SLOTS
        instrumented = {"kube-apiserver", "kube-controller-manager", "kube-scheduler", "kube-proxy"}
        return {
            "node_artifact": {"archive": "/private/node.tar.gz", "sha256": "a" * 64,
                              "manifest": "/private/expected.json", "manifest_sha256": "b" * 64},
            "image_pins": {role: {
                "source_ref": (f"oci-archive:/private/{role}.tar" if role in instrumented
                               else f"registry.k8s.io/{repository}") + "@sha256:" + "c" * 64,
                "config_digest": "sha256:" + "d" * 64,
            } for role, repository, _tag, _controller in KUBE_IMAGE_SLOTS},
        }

    def resolve(self, options):
        return self.descriptor().DESCRIPTOR.resolve_options(options, Path("test.yaml"), "options")

    def test_descriptor_resolves_pure_inputs_and_nine_images(self):
        with mock.patch.object(Path, "open", side_effect=AssertionError("unexpected I/O")), \
                mock.patch.object(Path, "stat", side_effect=AssertionError("unexpected I/O")):
            config = self.resolve(self.options())
        descriptor = self.descriptor().DESCRIPTOR
        self.assertEqual(descriptor.name, "kubecontrol")
        self.assertEqual(config["kube_version"], "v1.27.0")
        resources = [SimpleNamespace(vm_id=1, tier="cloud", tags={"role": "controller"}),
                     SimpleNamespace(vm_id=2, tier="cloud", tags={"role": "worker"})]
        selection = SimpleNamespace(config=config, assigned_vm_ids=(1, 2))
        actions = descriptor.plan_actions(selection, resources)
        images = descriptor.plan_images(selection, "software:kubecontrol", resources, actions)
        self.assertEqual(len(images), 9)
        self.assertEqual(descriptor.placement_tags(resources, config)[1]["role"], "controller")
        resources[0].tier = "edge"
        with self.assertRaises(ValueError):
            descriptor.placement_tags(resources, config)

    def test_versions_repositories_missing_inputs_and_cri_profile_fail(self):
        cases = []
        for key in ("image_pins", "node_artifact"):
            options = self.options()
            del options[key]
            cases.append(options)
        for key, value in (("kube_version", "v1.35.0"), ("cri_profile", {}),
                           ("flannel_manifest_sha256", "0" * 64)):
            options = self.options()
            options[key] = value
            cases.append(options)
        for role, source in (("etcd", "oci-archive:/private/etcd.tar"),
                             ("pause", "foreign.invalid/pause"),
                             ("kube-proxy", "registry.k8s.io/kube-proxy")):
            options = self.options()
            options["image_pins"][role]["source_ref"] = source + "@sha256:" + "a" * 64
            cases.append(options)
        for options in cases:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.resolve(options)

    def test_locator_is_closed_canonical_and_hash_pinned(self):
        from modules.software.kubecontrol.node_artifact import resolve_option
        valid = self.options()["node_artifact"]
        for key, value in (("archive", "relative"), ("manifest", "/a/../b"),
                           ("archive", "//private/file"), ("archive", "/private//file"),
                           ("sha256", "sha256:" + "a" * 64), ("manifest_sha256", "A" * 64),
                           ("extra", True), ("archive", "/private/./file")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                resolve_option(dict(valid, **{key: value}))
        with self.assertRaises(ValueError):
            resolve_option({})

    def test_locator_accepts_immutable_mappings_without_relaxing_its_closed_contract(self):
        from modules.software.kubecontrol.node_artifact import resolve_option
        valid = self.options()['node_artifact']
        normalized = resolve_option(MappingProxyType(valid))
        self.assertEqual(normalized, valid)
        self.assertIs(type(normalized), dict)
        for value in (None, [], tuple(valid.items()), 'archive',
                      MappingProxyType({**valid, 'extra': True}),
                      MappingProxyType({**valid, 'archive': 'relative'}),
                      MappingProxyType({**valid, 'sha256': 'A' * 64})):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resolve_option(value)

    def fixture(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, candidate = create_candidate(root)
        directory = root / "node"
        result = artifacts.prepare_node_archive(candidate, source, directory)
        option = {"archive": str(directory / "node.tar.gz"),
                  "sha256": result["node_archive"]["sha256"],
                  "manifest": str(directory / "expected.json"),
                  "manifest_sha256": hashlib.sha256(
                      (directory / "expected.json").read_bytes()).hexdigest()}
        return artifacts, result, option

    def save_manifest(self, module, result, option):
        raw = module.canonical(result)
        Path(option["manifest"]).chmod(0o600)
        Path(option["manifest"]).write_bytes(raw)
        option["manifest_sha256"] = hashlib.sha256(raw).hexdigest()

    def test_verified_record_contains_only_runtime_inputs(self):
        from modules.software.kubecontrol.node_artifact import verify_node_artifact
        module, result, option = self.fixture()
        artifact = verify_node_artifact(option)
        self.assertEqual(artifact.archive, Path(option["archive"]))
        self.assertEqual(set(artifact.member_hashes), set(module.NODE_ROLES))
        self.assertEqual(artifact.source, result["source"])
        self.assertEqual(artifact.native_requirements, result["native_requirements"])

    def test_manifest_and_archive_share_the_callers_read_budget(self):
        from modules.software.kubecontrol.archive import Budget
        from modules.software.kubecontrol.node_artifact import verify_node_artifact
        _, _, option = self.fixture()
        total = sum(Path(option[key]).stat().st_size + 1 for key in ("manifest", "archive"))
        budget = Budget(read_cap=total - 1)
        with self.assertRaisesRegex(ValueError, "read byte cap"):
            verify_node_artifact(option, budget=budget)
        self.assertEqual(budget.read_bytes, total)
        exact = Budget(read_cap=total)
        verify_node_artifact(option, budget=exact)
        self.assertEqual(exact.read_bytes, total)

    def test_missing_corrupt_hash_and_symlink_inputs_fail(self):
        from modules.software.kubecontrol.node_artifact import verify_node_artifact
        _module, _result, option = self.fixture()
        for key in ("sha256", "manifest_sha256"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                verify_node_artifact(dict(option, **{key: "0" * 64}))
        for key in ("archive", "manifest"):
            with self.subTest(key=key), self.assertRaises((ValueError, OSError)):
                verify_node_artifact(dict(option, **{key: option[key] + ".missing"}))
        link = Path(option["archive"]).with_name("link.tar.gz")
        link.symlink_to(option["archive"])
        with self.assertRaises((ValueError, OSError)):
            verify_node_artifact(dict(option, archive=str(link)))
        Path(option["archive"]).chmod(0o600)
        Path(option["archive"]).write_bytes(b"corrupt")
        with self.assertRaises((ValueError, OSError)):
            verify_node_artifact(option)

    def test_manifest_shape_native_projection_and_binary_members_fail_closed(self):
        from modules.software.kubecontrol.node_artifact import verify_node_artifact
        module, result, option = self.fixture()
        cases = []
        for key, value in (("kind", "foreign"), ("schema_version", True),
                           ("platform", "linux/arm64"), ("epoch", -1),
                           ("source", {}), ("native_requirements", {})):
            cases.append(dict(result, **{key: value}))
        for mutate in (lambda v: v["node_members"].pop("kubernetes/node/bin/kubelet"),
                       lambda v: v["node_members"]["kubernetes/node/bin/kubelet"].update(
                           mode=0o644),
                       lambda v: v["node_members"].update({"../escape": {"kind": "directory"}}),
                       lambda v: v["native_requirements"]["kubelet"].update(CGO_ENABLED="unknown"),
                       lambda v: v["native_requirements"]["kubelet"].update(ELF_needed_lines=[1]),
                       lambda v: v["source"].update(epoch="1"),
                       lambda v: v["node_archive"].update(sha256="0" * 64)):
            value = copy.deepcopy(result)
            mutate(value)
            cases.append(value)
        for value in cases:
            self.save_manifest(module, value, option)
            with self.subTest(value=value), self.assertRaises(ValueError):
                verify_node_artifact(option)

    def test_pinned_manifest_rejects_ambiguous_json_in_an_unused_field(self):
        from modules.software.kubecontrol.node_artifact import verify_node_artifact
        _, _, option = self.fixture()
        manifest = Path(option["manifest"])
        manifest.chmod(0o600)
        original = manifest.read_bytes()
        for value in (b'1e-7', b'1e999', b'-1e999', b'NaN', b'Infinity', b'-Infinity',
                      b'{"a":1,"a":2}', b'broken'):
            raw = b'{"extra":[' + value + b'],' + original[1:]
            manifest.write_bytes(raw)
            option["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
            with self.subTest(value=value):
                if value == b'1e-7':
                    verify_node_artifact(option)
                else:
                    with self.assertRaises(ValueError):
                        verify_node_artifact(option)

    def test_rehashed_corrupt_archive_is_rejected(self):
        from modules.software.kubecontrol.node_artifact import verify_node_artifact
        module, result, option = self.fixture()
        archive = Path(option["archive"])
        raw = archive.read_bytes()
        damaged = raw[:-8] + bytes(8)
        archive.chmod(0o600)
        archive.write_bytes(damaged)
        option["sha256"] = hashlib.sha256(damaged).hexdigest()
        result["node_archive"]["sha256"] = option["sha256"]
        self.save_manifest(module, result, option)
        with self.assertRaises((ValueError, zlib.error)):
            verify_node_artifact(option)


if __name__ == "__main__":
    unittest.main()
