"""Offline checks for the ordinary external workload's exact scope and image pin."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import shutil
import tempfile
import unittest

import yaml

from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import verified_image_ref
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import load_lock, prepare_lock, write_lock
from resource_manager.owned_plan import ModuleInvocation, build_plan


_ROOT = Path(__file__).resolve().parents[2]
_CASE = _ROOT / "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"
_LEAF = "sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f"
_CONFIG = "sha256:b116e155074440ffd9e449559433feb4cd2341eb3554b1da1c638c976e56451d"
_OWNER = "benchmark.stage:ordinary-proof"
_RUNTIME = "127.0.0.1:15300"


class OrdinaryWorkloadTests(unittest.TestCase):
    """Validate the native YAML, planned declaration and portable lock together."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.source = yaml.safe_load(_CASE.read_bytes())
        self.source["use"].pop("software")
        self.source["run"]["targets"] = ["infrastructure", "software", "benchmark"]
        clusters = self.source["infrastructure"]["clusters"]
        other_endpoint = deepcopy(clusters[1])
        other_endpoint["id"] = "endpoint-2"
        other_endpoint["resources"]["vms"]["count"] = 1
        clusters[1]["resources"]["vms"]["count"] = 1
        clusters.append(other_endpoint)
        self.source["software"] = {"modules": [{
            "id": "endpoint-runtime", "type": "endpoint_runtime",
            "assign_to": {"match": {"cluster": "endpoint-1"}}, "config": {},
        }]}
        self.source["benchmark"] = {
            "id": "ordinary-proof", "type": "ordinary_workload",
            "assign_to": {"match": {"cluster": "endpoint-1"}},
            "config": {
                "argv": ["/bin/echo", "continuum-ordinary"],
                "timeout_seconds": 15,
                "image_pins": {"workload": {
                    "source_ref": f"docker.io/library/busybox@{_LEAF}", "config_digest": _CONFIG,
                }},
            },
        }

    def resolve(self, source=None):
        """Resolve the fixture through canonical descriptor discovery."""
        path = self.directory / "experiment.yaml"
        source = deepcopy(self.source if source is None else source)
        software = source.pop("software")
        source["use"]["software"] = "software.yaml"
        (self.directory / "software.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "kind": "ContinuumSoftware", "software": software,
        }), encoding="utf-8")
        path.write_text(yaml.safe_dump(source), encoding="utf-8")
        return resolve_experiment(path)

    def test_exact_assignment_and_typed_image_survive_lock_replay(self):
        """Replay retains the exact declaration and owner/role lookup."""
        experiment = self.resolve()
        path = self.directory / "experiment.lock.json"
        write_lock(path, experiment)
        replayed, plan = load_lock(path)
        self.assertEqual(replayed, experiment)
        benchmark = plan.phases[-1]
        action, = benchmark.actions
        self.assertEqual(action.owner.kind, ModuleKind.BENCHMARK)
        self.assertEqual(action.owner.id, "ordinary-proof")
        self.assertEqual(action.action, ModuleInvocation((3,)))
        image, = benchmark.images
        self.assertEqual((image.owner, image.role, image.target_vm_ids, image.platform),
                         (_OWNER, "workload", (3,), "linux/amd64"))
        self.assertEqual(image.expected_config_digest, _CONFIG)
        self.assertEqual(image.source_ref, f"docker.io/library/busybox@{_LEAF}")
        ref = f"{_RUNTIME}/ordinary-workload@{_LEAF}"
        refs = {"ordinary-workload": ref}
        self.assertEqual(verified_image_ref(benchmark.images, refs, _RUNTIME, _OWNER, "workload"),
                         ref)
        with self.assertRaisesRegex(ValueError, "No image declaration"):
            verified_image_ref(benchmark.images, refs, _RUNTIME, _OWNER, "publisher")
        with self.assertRaisesRegex(ValueError, "No image declaration"):
            verified_image_ref(
                benchmark.images, refs, _RUNTIME, "benchmark.stage:other", "workload",
            )
        refs["ordinary-workload"] = f"{_RUNTIME}/ordinary-workload@{_CONFIG}"
        with self.assertRaisesRegex(ValueError, "Unexpected verified image digest"):
            verified_image_ref(benchmark.images, refs, _RUNTIME, _OWNER, "workload")

    def test_external_repository_is_an_input_to_the_full_lock(self):
        """Repository and argv inputs affect the full lock without software resume drift."""
        original = prepare_lock(self.resolve())
        pins = self.source["benchmark"]["config"]["image_pins"]
        pins["workload"]["source_ref"] = f"example.org/team/example@{_CONFIG}"
        changed = prepare_lock(self.resolve())
        self.assertNotEqual(original.serialized, changed.serialized)
        self.assertEqual(original.resume_fingerprint, changed.resume_fingerprint)
        self.assertEqual(changed.plan.image_declarations[0].source_ref,
                         f"example.org/team/example@{_CONFIG}")
        self.source["benchmark"]["config"]["argv"] = ["/bin/echo", "changed"]
        arguments_changed = prepare_lock(self.resolve())
        self.assertNotEqual(changed.serialized, arguments_changed.serialized)
        self.assertEqual(changed.resume_fingerprint, arguments_changed.resume_fingerprint)

    def test_missing_endpoint_runtime_rejects_before_planning(self):
        """The workload cannot resolve without its declared runtime capability."""
        self.source["software"]["modules"] = []
        with self.assertRaisesRegex(ValueError, "capability.endpoint_runtime"):
            self.resolve()

    def test_wrong_endpoint_assignment_rejects_even_with_runtime_elsewhere(self):
        """A runtime assigned only to another endpoint cannot satisfy this workload."""
        self.source["software"]["modules"][0]["assign_to"]["match"]["cluster"] = "endpoint-2"
        with self.assertRaisesRegex(ValueError, "capability.endpoint_runtime.*assignment"):
            self.resolve()

    def test_broad_endpoint_assignment_cannot_expand_the_workload(self):
        """A broad selector cannot implicitly create multiple workload replicas."""
        assignment = {"match": {"tier": "endpoint"}}
        self.source["software"]["modules"][0]["assign_to"] = assignment
        self.source["benchmark"]["assign_to"] = assignment
        with self.assertRaisesRegex(ValueError, "exactly one assigned endpoint"):
            build_plan(self.resolve())

    def test_planner_rechecks_non_endpoint_assignment(self):
        """Replaced resolved data still faces the descriptor placement guard."""
        experiment = self.resolve()
        experiment = replace(
            experiment, benchmark=replace(experiment.benchmark, assigned_vm_ids=(1,)),
        )
        with self.assertRaisesRegex(ValueError, "assigned endpoint"):
            build_plan(experiment)

    def test_invalid_options_reject_during_resolution(self):
        """Reject invalid argument, deadline and source identities before provisioning."""
        for key, value in (
            ("argv", []), ("argv", ["echo"]), ("argv", ["/bin/echo", "bad\0arg"]),
            ("argv", ["/bin/echo", "bad\narg"]), ("argv", ["/bin/echo", "bad\x7farg"]),
            ("argv", ["/bin/echo", 1]), ("argv", ["/bin/echo"] * 65),
            ("argv", ["/bin/echo", "x" * 4097]),
            ("timeout_seconds", True), ("timeout_seconds", 0), ("timeout_seconds", 301),
            ("image_pins", {}), ("image_pins", {"workload": {"config_digest": _CONFIG}}),
            ("image_pins", {"workload": {
                "source_ref": "busybox:latest", "config_digest": _CONFIG,
            }}),
            ("image_pins", {"workload": {
                "source_ref": f"localhost:5000/busybox@{_LEAF}", "config_digest": _CONFIG,
            }}),
        ):
            with self.subTest(key=key, value=value):
                source = deepcopy(self.source)
                source["benchmark"]["config"][key] = value
                with self.assertRaisesRegex(ValueError, key):
                    self.resolve(source)
        source = deepcopy(self.source)
        source["benchmark"]["config"]["unexpected"] = True
        with self.assertRaisesRegex(ValueError, "unexpected"):
            self.resolve(source)
