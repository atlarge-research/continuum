"""Check process-bound guest cgroup observations with small synthetic kernel files."""

from copy import deepcopy
import importlib
from pathlib import Path
import tempfile
import unittest


class KernelResourcesTests(unittest.TestCase):
    """A configured OCI policy cannot substitute for a stable running kernel observation."""

    def setUp(self):
        self.module = importlib.import_module("modules.benchmarks.kernel_resources")
        temporary = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.proc, self.cgroups = self.root / "proc", self.root / "cgroups"
        self.cid, self.pod = "a" * 64, "00000000-0000-0000-0000-000000000001"
        self.path = ("/kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod"
                     + self.pod.replace("-", "_") + ".slice/cri-containerd-" + self.cid + ".scope")
        self.request = {"pid": 123, "container_id": self.cid, "runtime": "cri", "pod_uid": self.pod}
        for name in ("self", "1"):
            directory = self.proc / name / "ns"
            directory.mkdir(parents=True)
            (directory / "cgroup").symlink_to("cgroup:[42]")
        (self.proc / "self/mountinfo").write_text(
            "42 1 0:28 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n")
        (self.proc / "123").mkdir()
        (self.proc / "123/stat").write_text(
            "123 (command with ) spaces) S " + "0 " * 18 + "321 " + "0 " * 30 + "\n")
        (self.proc / "123/cgroup").write_text("0::" + self.path + "\n")
        leaf = self.cgroups / self.path.lstrip("/")
        leaf.mkdir(parents=True)
        for directory in (leaf, *leaf.parents):
            if directory == self.cgroups:
                break
            (directory / "cpu.max").write_text("max 100000\n")
            (directory / "memory.max").write_text("max\n")
        (leaf / "cpu.max").write_text("100000 100000\n")
        (leaf / "memory.max").write_text("1073741824\n")
        (leaf / "cpu.stat").write_text(
            "usage_usec 200\nuser_usec 150\nsystem_usec 50\nnr_periods 3\n"
            "nr_throttled 1\nthrottled_usec 5\n")
        (leaf / "memory.current").write_text("2048\n")
        (leaf / "memory.events").write_text("low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n")
        self.leaf = leaf
        self.allocation = {"cpu_millicores": 1000, "memory_bytes": 2**30}

    def collect(self):
        """Test-only roots never enter the guest command's JSON request contract."""
        return self.module.collect(self.request, proc_root=self.proc, cgroup_root=self.cgroups)

    def verify(self, record):
        """Bind the native request and actual kernel limits to explicit resource units."""
        return self.module.verify(record, self.request, self.allocation)

    def test_running_process_identity_limits_and_point_usage(self):
        """The complete view, process birth and kernel hierarchy are independently visible."""
        raw = self.collect()
        proof = self.verify(raw)
        self.assertEqual(proof["status"], "matches")
        self.assertEqual(proof["pid"], 123)
        self.assertEqual(proof["start_ticks"], 321)
        self.assertEqual(proof["cpu_quota_us"], 100000)
        self.assertEqual(proof["memory_limit_bytes"], 2**30)
        self.assertEqual(proof["usage"]["cpu_stat"]["usage_usec"], 200)
        self.assertEqual(proof["usage"]["memory_current_bytes"], 2048)
        self.assertIn("sample", proof["limits"])

    def test_subtree_mount_or_hidden_cgroup_namespace_is_rejected(self):
        """Unseen ancestors cannot be treated as an unlimited hierarchy."""
        (self.proc / "self/mountinfo").write_text(
            "42 1 0:28 /hidden /sys/fs/cgroup rw - cgroup2 cgroup rw\n")
        with self.assertRaises(ValueError):
            self.collect()
        (self.proc / "self/mountinfo").write_text(
            "42 1 0:28 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n")
        (self.proc / "self/ns/cgroup").unlink()
        (self.proc / "self/ns/cgroup").symlink_to("cgroup:[43]")
        with self.assertRaises(ValueError):
            self.collect()

    def test_other_container_pod_and_traversal_are_rejected(self):
        """A PID alone cannot authorize attribution to an unrelated resource group."""
        for path in (self.path.replace(self.cid, "b" * 64),
                     self.path.replace("000000000001", "000000000002"), "/../../elsewhere"):
            with self.subTest(path=path):
                (self.proc / "123/cgroup").write_text("0::" + path + "\n")
                with self.assertRaises(ValueError):
                    self.collect()

    def test_invalid_requests_fail_before_kernel_reads(self):
        """Booleans, injected paths and unknown runtime kinds are not process identities."""
        original = deepcopy(self.request)
        for key, value in (("pid", True), ("pid", 0), ("container_id", "../bad"),
                           ("runtime", "unknown"), ("pod_uid", "bad")):
            with self.subTest(key=key, value=value):
                self.request = {**original, key: value}
                with self.assertRaises(ValueError):
                    self.collect()

    def test_changed_native_process_or_policy_is_rejected(self):
        """A second PID incarnation or cgroup change invalidates the collection window."""
        original = self.collect()
        for mutation in ("start_ticks", "cgroup", "limits", "pid"):
            with self.subTest(mutation=mutation):
                record = deepcopy(original)
                if mutation == "limits":
                    record["after"]["limits"][-1]["cpu_max"] = "50000 100000"
                elif mutation == "cgroup":
                    record["after"]["process"][mutation] = "/foreign"
                else:
                    record["after"]["process"][mutation] += 1
                with self.assertRaises(ValueError):
                    self.verify(record)

    def test_leaf_policy_mismatch_and_tighter_ancestor_are_distinct(self):
        """A parent cap can restrict the leaf; a shared cap never promises exclusive CPU."""
        for name, value in (("cpu.max", "50000 100000\n"), ("memory.max", "536870912\n")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                original = (self.leaf / name).read_text()
                (self.leaf / name).write_text(value)
                try:
                    self.verify(self.collect())
                finally:
                    (self.leaf / name).write_text(original)
        (self.leaf.parent / "cpu.max").write_text("50000 100000\n")
        proof = self.verify(self.collect())
        self.assertEqual(proof["status"], "ancestor_restricted")
        self.assertTrue(proof["tighter_ancestor_caps"])

    def test_malformed_or_duplicate_kernel_counters_are_rejected(self):
        """Counter samples preserve actual integers rather than silently normalizing bad bytes."""
        for content in ("usage_usec 1\nusage_usec 2\n", "usage_usec -1\n", "usage_usec NaN\n"):
            with self.subTest(content=content):
                (self.leaf / "cpu.stat").write_text(content)
                with self.assertRaises(ValueError):
                    self.verify(self.collect())

    def test_native_docker_process_uses_its_own_leaf_without_a_pod_claim(self):
        """Endpoint Docker and worker CRI use explicit different container leaf names."""
        docker_path = "/system.slice/docker-" + self.cid + ".scope"
        destination = self.cgroups / docker_path.lstrip("/")
        destination.parent.mkdir()
        self.leaf.rename(destination)
        (destination.parent / "cpu.max").write_text("max 100000\n")
        (destination.parent / "memory.max").write_text("max\n")
        (self.proc / "123/cgroup").write_text("0::" + docker_path + "\n")
        self.request.update(runtime="docker", pod_uid=None)
        self.assertEqual(self.verify(self.collect())["status"], "matches")

    def test_incomplete_ancestor_or_forged_attribution_is_rejected(self):
        """The verifier rechecks the raw identity and complete ancestry independently."""
        original = self.collect()
        for fault in ("ancestor", "container", "view"):
            with self.subTest(fault=fault):
                record = deepcopy(original)
                if fault == "view":
                    record["view_after"]["init_namespace"] = "cgroup:[99]"
                elif fault == "ancestor":
                    for when in ("before", "after"):
                        record[when]["limits"][1]["cpu_max"] = None
                else:
                    for when in ("before", "after"):
                        record[when]["process"]["cgroup"] = self.path.replace(self.cid, "b" * 64)
                        for row in record[when]["limits"]:
                            row["path"] = row["path"].replace(self.cid, "b" * 64)
                with self.assertRaises(ValueError):
                    self.verify(record)

    def test_non_page_aligned_memory_retains_requested_bytes_and_kernel_rounding(self):
        """Supported fractional GiB values are compared with the actual guest page size."""
        self.allocation["memory_bytes"] = 107374183
        (self.leaf / "memory.max").write_text("107376640\n")
        raw = self.collect()
        raw["page_size_bytes"] = 4096
        proof = self.verify(raw)
        self.assertEqual(proof["requested_memory_bytes"], 107374183)
        self.assertEqual(proof["memory_limit_bytes"], 107376640)
        self.assertEqual(proof["page_size_bytes"], 4096)
        (self.leaf / "memory.max").write_text("107380736\n")
        with self.assertRaises(ValueError):
            self.verify(self.collect())

    def test_collector_error_envelope_distinguishes_disappearance_from_validation(self):
        """Only a missing/dead native process can authorize a bounded disappearance result."""
        raw = self.module.invoke(self.request, proc_root=self.proc, cgroup_root=self.cgroups)
        self.assertEqual(raw["kind"], "ContinuumGuestKernelResources")
        (self.proc / "123/cgroup").write_text("0::/foreign\n")
        raw = self.module.invoke(self.request, proc_root=self.proc, cgroup_root=self.cgroups)
        self.assertEqual(raw["category"], "invalid_observation")
        with self.assertRaises(ValueError):
            self.module.verify(raw, self.request, self.allocation)
        (self.proc / "123/cgroup").write_text("0::" + self.path + "\n")
        (self.leaf / "cpu.max").unlink()
        raw = self.module.invoke(self.request, proc_root=self.proc, cgroup_root=self.cgroups)
        self.assertEqual(raw["category"], "invalid_observation")
        (self.proc / "123/stat").unlink()
        raw = self.module.invoke(self.request, proc_root=self.proc, cgroup_root=self.cgroups)
        self.assertEqual(raw["category"], "process_disappeared")
        with self.assertRaises(self.module.ProcessDisappeared):
            self.module.verify(raw, self.request, self.allocation)


if __name__ == "__main__":
    unittest.main()
