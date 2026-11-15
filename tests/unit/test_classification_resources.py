"""Allocation arithmetic and native runtime-policy evidence, without a runtime."""

from copy import deepcopy
import unittest

from modules.benchmarks.image_classification import resources


def options(cpu=0.5, memory=0.5):
    return {f"application_{role}_{resource}": value
            for role in ("worker", "endpoint")
            for resource, value in (("cpu", cpu), ("memory", memory))}


def cri_record(allocation):
    return {"info": {"runtimeType": "io.containerd.runc.v2", "runtimeSpec": {"linux": {
        "resources": {"cpu": {"quota": allocation["cpu_millicores"] * 100,
                               "period": 100000},
                      "memory": {"limit": allocation["memory_bytes"]}},
    }}}}


class ClassificationResourcesTests(unittest.TestCase):
    def test_paired_docker_bounds_preserve_existing_cri_allocations(self):
        """The new backend cannot silently constrain the accepted Kubernetes encoding."""
        ordinary = options()
        self.assertEqual(resources.allocations(ordinary), resources.paired_allocations(ordinary))
        for key, value in (("application_worker_cpu", 100000),
                           ("application_worker_memory", 0.001)):
            changed = {**ordinary, key: value}
            resources.allocations(changed)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Docker"):
                resources.paired_allocations(changed)

    def test_five_f6_levels_use_exact_gib_and_millicpu(self):
        for value in (0.5, 1, 2, 4, 8):
            allocation = resources.allocations(options(value, value))
            for role in ("subscriber", "publisher"):
                self.assertEqual(allocation[role]["memory_bytes"], int(value * 2**30))
                self.assertEqual(allocation[role]["cpu_millicores"], int(value * 1000))
                self.assertEqual(allocation[role]["declared_memory_gib"], value)

    def test_fractional_inputs_round_up_explicitly_without_float_overflow(self):
        result = resources.allocations(options(0.01001, 0.01))["subscriber"]
        self.assertEqual(result["cpu_millicores"], 11)
        self.assertEqual(result["memory_bytes"], 10737419)
        for value in (True, 0, -1, 0.0001, float("nan"), float("inf"), 1e308, 10**400):
            for key in options():
                with self.subTest(value=value, key=key):
                    invalid = {**options(), key: value}
                    with self.assertRaisesRegex(ValueError, key):
                        resources.allocations(invalid)

    def test_actual_runtime_minima_and_integer_caps_fail_with_the_option_key(self):
        for key, value in (("application_worker_cpu", 0.001),
                           ("application_endpoint_cpu", 0.001),
                           ("application_endpoint_memory", 0.001),
                           ("application_worker_memory", 2**33),
                           ("application_endpoint_cpu", 100000)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                resources.allocations({**options(), key: value})
        result = resources.allocations({**options(), "application_worker_memory": 0.001})
        self.assertEqual(result["subscriber"]["memory_bytes"], 1073742)
        # Worker CRI quota does not use Docker's NanoCpus multiplication.
        result = resources.allocations({**options(), "application_worker_cpu": 100000})
        self.assertEqual(result["subscriber"]["cpu_millicores"], 100000000)

    def test_api_quantities_compare_by_value_with_requests_and_limits(self):
        allocation = resources.allocations(options())["subscriber"]
        for cpu, memory in (("500m", "512Mi"), ("0.5", "536870912"),
                            ("5e-1", "0.5Gi"), ("500000000n", "524288Ki")):
            fields = {"cpu": cpu, "memory": memory}
            resources.check_pod_resources({"requests": fields, "limits": fields}, allocation)
        for fields in ({"requests": {"cpu": "500m", "memory": "512Mi"}},
                       {"requests": {"cpu": "500m", "memory": "500Mi"},
                        "limits": {"cpu": "500m", "memory": "512Mi"}}):
            with self.assertRaisesRegex(ValueError, "resources"):
                resources.check_pod_resources(fields, allocation)
        for quantity in ("1e9999", "-1", "NaN", "x", "1" * 200):
            with self.assertRaises(ValueError):
                fields = {"cpu": quantity, "memory": "512Mi"}
                resources.check_pod_resources({"requests": fields, "limits": fields}, allocation)

    def test_cri_requires_actual_oci_quota_period_and_memory(self):
        allocation = resources.allocations(options())["subscriber"]
        record = cri_record(allocation)
        observed = resources.cri_policy(record, allocation)
        self.assertEqual(observed["cpu_quota_us"], 50000)
        self.assertEqual(observed["memory_limit_bytes"], 536870912)
        for quota in (None, 0, -1, True, 49000):
            wrong = deepcopy(record)
            wrong["info"]["runtimeSpec"]["linux"]["resources"]["cpu"]["quota"] = quota
            with self.subTest(quota=quota), self.assertRaises(ValueError):
                resources.cri_policy(wrong, allocation)
        for wrong in ({"status": {"resources": record["info"]}},
                      {"info": {"runtimeSpec": {"linux": {"resources": {}}}}}):
            with self.assertRaises(ValueError):
                resources.cri_policy(wrong, allocation)

    def test_docker_accepts_one_active_cpu_representation_and_exact_memory(self):
        allocation = resources.allocations(options())["publisher"]
        host = {"Memory": allocation["memory_bytes"], "NanoCpus": 500000000,
                "CpuQuota": 0, "CpuPeriod": 0}
        self.assertEqual(resources.docker_policy({"HostConfig": host}, allocation)
                         ["cpu_nanocpus"], 500000000)
        explicit = {**host, "NanoCpus": 0, "CpuQuota": 50000, "CpuPeriod": 100000}
        resources.docker_policy({"HostConfig": explicit}, allocation)
        for changes in ({"NanoCpus": 0}, {"NanoCpus": True}, {"Memory": 0},
                        {"Memory": 524288000}, {"NanoCPUs": 500000000, "NanoCpus": 0},
                        {"CpuQuota": 50000}, {"CpuPeriod": 100000}, {"NanoCpus": 499000000}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                resources.docker_policy({"HostConfig": {**host, **changes}}, allocation)


if __name__ == "__main__":
    unittest.main()
