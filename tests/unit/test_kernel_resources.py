"""Check process-bound guest cgroup observations with small synthetic kernel files."""

from copy import deepcopy
import unittest

from tests.unit.workload_fixtures import KernelResources


class KernelResourcesTests(unittest.TestCase):
    """A configured OCI policy cannot substitute for a stable running kernel observation."""

    def test_running_process_identity_limits_and_point_usage(self):
        """The complete view, process birth and kernel hierarchy are independently visible."""
        fixture = KernelResources(self)
        raw = fixture.collect()
        proof = fixture.verify(raw)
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
        fixture = KernelResources(self)
        (fixture.proc / "self/mountinfo").write_text(
            "42 1 0:28 /hidden /sys/fs/cgroup rw - cgroup2 cgroup rw\n")
        with self.assertRaises(ValueError):
            fixture.collect()
        (fixture.proc / "self/mountinfo").write_text(
            "42 1 0:28 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n")
        (fixture.proc / "self/ns/cgroup").unlink()
        (fixture.proc / "self/ns/cgroup").symlink_to("cgroup:[43]")
        with self.assertRaises(ValueError):
            fixture.collect()

    def test_other_container_pod_and_traversal_are_rejected(self):
        """A PID alone cannot authorize attribution to an unrelated resource group."""
        fixture = KernelResources(self)
        for path in (fixture.path.replace(fixture.cid, "b" * 64),
                     fixture.path.replace("000000000001", "000000000002"), "/../../elsewhere"):
            with self.subTest(path=path):
                (fixture.proc / "123/cgroup").write_text("0::" + path + "\n")
                with self.assertRaises(ValueError):
                    fixture.collect()

    def test_invalid_requests_fail_before_kernel_reads(self):
        """Booleans, injected paths and unknown runtime kinds are not process identities."""
        fixture = KernelResources(self)
        original = deepcopy(fixture.request)
        for key, value in (("pid", True), ("pid", 0), ("container_id", "../bad"),
                           ("runtime", "unknown"), ("pod_uid", "bad")):
            with self.subTest(key=key, value=value):
                fixture.request = {**original, key: value}
                with self.assertRaises(ValueError):
                    fixture.collect()

    def test_changed_native_process_or_policy_is_rejected(self):
        """A second PID incarnation or cgroup change invalidates the collection window."""
        fixture = KernelResources(self)
        original = fixture.collect()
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
                    fixture.verify(record)

    def test_leaf_policy_mismatch_and_tighter_ancestor_are_distinct(self):
        """A parent cap can restrict the leaf; a shared cap never promises exclusive CPU."""
        fixture = KernelResources(self)
        for name, value in (("cpu.max", "50000 100000\n"), ("memory.max", "536870912\n")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                original = (fixture.leaf / name).read_text()
                (fixture.leaf / name).write_text(value)
                try:
                    fixture.verify(fixture.collect())
                finally:
                    (fixture.leaf / name).write_text(original)
        (fixture.leaf.parent / "cpu.max").write_text("50000 100000\n")
        proof = fixture.verify(fixture.collect())
        self.assertEqual(proof["status"], "ancestor_restricted")
        self.assertTrue(proof["tighter_ancestor_caps"])

    def test_malformed_or_duplicate_kernel_counters_are_rejected(self):
        """Counter samples preserve actual integers rather than silently normalizing bad bytes."""
        fixture = KernelResources(self)
        for content in ("usage_usec 1\nusage_usec 2\n", "usage_usec -1\n", "usage_usec NaN\n"):
            with self.subTest(content=content):
                (fixture.leaf / "cpu.stat").write_text(content)
                with self.assertRaises(ValueError):
                    fixture.verify(fixture.collect())

    def test_native_docker_process_uses_its_own_leaf_without_a_pod_claim(self):
        """Endpoint Docker and worker CRI use explicit different container leaf names."""
        fixture = KernelResources(self)
        docker_path = "/system.slice/docker-" + fixture.cid + ".scope"
        destination = fixture.cgroups / docker_path.lstrip("/")
        destination.parent.mkdir()
        fixture.leaf.rename(destination)
        (destination.parent / "cpu.max").write_text("max 100000\n")
        (destination.parent / "memory.max").write_text("max\n")
        (fixture.proc / "123/cgroup").write_text("0::" + docker_path + "\n")
        fixture.request.update(runtime="docker", pod_uid=None)
        self.assertEqual(fixture.verify(fixture.collect())["status"], "matches")

    def test_incomplete_ancestor_or_forged_attribution_is_rejected(self):
        """The verifier rechecks the raw identity and complete ancestry independently."""
        fixture = KernelResources(self)
        original = fixture.collect()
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
                        record[when]["process"]["cgroup"] = fixture.path.replace(
                            fixture.cid, "b" * 64)
                        for row in record[when]["limits"]:
                            row["path"] = row["path"].replace(fixture.cid, "b" * 64)
                with self.assertRaises(ValueError):
                    fixture.verify(record)

    def test_non_page_aligned_memory_retains_requested_bytes_and_kernel_rounding(self):
        """Supported fractional GiB values are compared with the actual guest page size."""
        fixture = KernelResources(self)
        fixture.allocation["memory_bytes"] = 107374183
        (fixture.leaf / "memory.max").write_text("107376640\n")
        raw = fixture.collect()
        raw["page_size_bytes"] = 4096
        proof = fixture.verify(raw)
        self.assertEqual(proof["requested_memory_bytes"], 107374183)
        self.assertEqual(proof["memory_limit_bytes"], 107376640)
        self.assertEqual(proof["page_size_bytes"], 4096)
        (fixture.leaf / "memory.max").write_text("107380736\n")
        with self.assertRaises(ValueError):
            fixture.verify(fixture.collect())

    def test_collector_error_envelope_distinguishes_disappearance_from_validation(self):
        """Only a missing/dead native process can authorize a bounded disappearance result."""
        fixture = KernelResources(self)
        raw = fixture.module.invoke(
            fixture.request, proc_root=fixture.proc, cgroup_root=fixture.cgroups)
        self.assertEqual(raw["kind"], "ContinuumGuestKernelResources")
        (fixture.proc / "123/cgroup").write_text("0::/foreign\n")
        raw = fixture.module.invoke(
            fixture.request, proc_root=fixture.proc, cgroup_root=fixture.cgroups)
        self.assertEqual(raw["category"], "invalid_observation")
        with self.assertRaises(ValueError):
            fixture.module.verify(raw, fixture.request, fixture.allocation)
        (fixture.proc / "123/cgroup").write_text("0::" + fixture.path + "\n")
        (fixture.leaf / "cpu.max").unlink()
        raw = fixture.module.invoke(
            fixture.request, proc_root=fixture.proc, cgroup_root=fixture.cgroups)
        self.assertEqual(raw["category"], "invalid_observation")
        (fixture.proc / "123/stat").unlink()
        raw = fixture.module.invoke(
            fixture.request, proc_root=fixture.proc, cgroup_root=fixture.cgroups)
        self.assertEqual(raw["category"], "process_disappeared")
        with self.assertRaises(fixture.module.ProcessDisappeared):
            fixture.module.verify(raw, fixture.request, fixture.allocation)


if __name__ == "__main__":
    unittest.main()
