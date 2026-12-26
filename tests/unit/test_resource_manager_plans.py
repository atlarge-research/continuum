"""Tests for QEMU base playbooks and Kata timestamp parsing."""

import unittest
from types import SimpleNamespace
from unittest import mock

from resource_manager import plans
from resource_manager.kube_kata import kube_kata


def _module(module_id, module_type, resolved_vm_ids=None):
    selector_id = "sel_" + module_id.replace("-", "_")
    return {
        "id": module_id,
        "type": module_type,
        "config": {},
        "selector_id": selector_id,
        "resolved_vm_ids": resolved_vm_ids or [1],
        "scope_identities": [{"kind": "selector", "selector_id": selector_id}],
    }


def _resource(vm_id, cluster_id, tier, index_in_cluster):
    return {
        "vm_id": vm_id,
        "cluster_id": cluster_id,
        "tier": tier,
        "index_in_cluster": index_in_cluster,
        "tags": {"tier": tier, "cluster": cluster_id},
    }


def _config(resource_manager, modules=None):
    modules = modules or [_module("k8s-main", "kubernetes")]
    return {
        "module": {"resource_manager": resource_manager},
        "domains": {"software": {"modules": modules}},
        "normalized": {
            "infrastructure": {
                "resources": [
                    _resource(1, "cloud-1", "cloud", 0),
                    _resource(2, "cloud-1", "cloud", 1),
                    _resource(3, "endpoint-1", "endpoint", 0),
                ]
            }
        },
    }


def _add_planner_snapshot(config, software_assignments=None):
    config["planner_snapshot"] = {
        "software_execution_order": [],
        "software_plan_entries": [],
        "software_module_assignments": software_assignments or [],
        "benchmark_stage_assignments": [],
    }
    return config


def _software_assignment(module_id, module_type, resolved_vm_ids=None, resolved_resources=None):
    resolved_vm_ids = resolved_vm_ids or [1]
    return {
        "id": module_id,
        "type": module_type,
        "selector_id": "sel_%s" % (module_id.replace("-", "_"),),
        "resolved_vm_ids": resolved_vm_ids,
        "resolved_resources": resolved_resources
        or [_resource(vm_id, "cloud-1", "cloud", vm_id - 1) for vm_id in resolved_vm_ids],
        "scope_identities": [
            {"kind": "selector", "selector_id": "sel_%s" % (module_id.replace("-", "_"),)}
        ],
    }


def _kata_trace_config():
    """Return one cloud worker expecting one Kata timestamp row."""
    return {
        "mode": "cloud",
        "cloud_ssh": ["ubuntu@10.0.0.1", "ubuntu@10.0.0.2"],
        "infrastructure": {"cloud_nodes": 2, "edge_nodes": 0},
        "domains": {"benchmark": {"pipeline": [{
            "id": "empty-kata-pod", "type": "empty_kata",
            "config": {"applications_per_worker": 1},
        }]}},
    }


class BaseInstallPlanTests(unittest.TestCase):
    def test_build_base_image_playbooks_deduplicates_and_includes_endpoint_when_enabled(self):
        rm_module = SimpleNamespace(
            base_install_playbook=lambda _config, tier: "playbooks/%s_base.yml" % (tier)
        )
        config = _config(
            resource_manager=rm_module,
            modules=[
                _module("k8s-main", "kubernetes"),
                _module("endpoint-runtime-main", "endpoint_runtime", resolved_vm_ids=[3]),
            ],
        )
        _add_planner_snapshot(
            config,
            [
                _software_assignment(
                    "endpoint-runtime-main",
                    "endpoint_runtime",
                    resolved_vm_ids=[3],
                    resolved_resources=[_resource(3, "endpoint-1", "endpoint", 0)],
                )
            ],
        )
        base_names = [
            "base_cloud_ubuntu",
            "base_edge_ubuntu",
            "base_endpoint_ubuntu",
            "base_cloud_ubuntu_alt",
        ]

        with mock.patch(
            "resource_manager.plans.endpoint.base_install_playbook",
            return_value="playbooks/resource_manager/endpoint_base_install.yml",
        ):
            playbooks = plans.build_base_image_playbooks(config, base_names)

        self.assertEqual(
            playbooks,
            [
                "playbooks/cloud_base.yml",
                "playbooks/edge_base.yml",
                "playbooks/resource_manager/endpoint_base_install.yml",
            ],
        )

    def test_build_base_image_playbooks_skips_endpoint_when_endpoint_runtime_disabled(self):
        rm_module = SimpleNamespace(
            base_install_playbook=lambda _config, tier: "playbooks/%s_base.yml" % (tier)
        )
        config = _config(resource_manager=rm_module)
        _add_planner_snapshot(config)
        base_names = ["base_endpoint_ubuntu", "base_cloud_ubuntu"]

        with mock.patch("resource_manager.plans.endpoint.base_install_playbook") as endpoint_playbook:
            playbooks = plans.build_base_image_playbooks(config, base_names)

        endpoint_playbook.assert_not_called()
        self.assertEqual(playbooks, ["playbooks/cloud_base.yml"])

    def test_build_base_image_playbooks_skips_endpoint_when_runtime_not_on_endpoint(self):
        rm_module = SimpleNamespace(
            base_install_playbook=lambda _config, tier: "playbooks/%s_base.yml" % (tier)
        )
        config = _config(
            resource_manager=rm_module,
            modules=[
                _module("k8s-main", "kubernetes"),
                _module("endpoint-runtime-main", "endpoint_runtime", resolved_vm_ids=[1]),
            ],
        )
        _add_planner_snapshot(
            config,
            [
                _software_assignment(
                    "endpoint-runtime-main",
                    "endpoint_runtime",
                    resolved_vm_ids=[1],
                )
            ],
        )

        with mock.patch("resource_manager.plans.endpoint.base_install_playbook") as endpoint_playbook:
            playbooks = plans.build_base_image_playbooks(
                config,
                ["base_endpoint_ubuntu", "base_cloud_ubuntu"],
            )

        endpoint_playbook.assert_not_called()
        self.assertEqual(playbooks, ["playbooks/cloud_base.yml"])

    def test_build_base_image_playbooks_fails_when_rm_has_no_base_install_hook(self):
        config = _config(resource_manager=SimpleNamespace())
        _add_planner_snapshot(config)
        with mock.patch(
            "resource_manager.plans.config_access.has_addon",
            return_value=False,
        ), mock.patch(
            "resource_manager.plans.config_access.orchestrator_name",
            return_value="kubernetes",
        ):
            with self.assertRaises(SystemExit):
                plans.build_base_image_playbooks(config, ["base_cloud_ubuntu"])


class KataTimestampTests(unittest.TestCase):
    """Preserve Jaeger trace selection, retries and failure handling."""

    def test_kube_kata_timestamps_skip_incomplete_jaeger_traces(self):
        complete_trace = [
            {"operationName": "rootSpan", "startTime": 100, "duration": 1},
            {"operationName": "StartVM", "startTime": 110, "duration": 20},
            {"operationName": "connect", "startTime": 140, "duration": 5},
            {"operationName": "ttrpc.StartContainer", "startTime": 150, "duration": 2},
            {"operationName": "ttrpc.StartContainer", "startTime": 160, "duration": 3},
        ]
        incomplete_trace = [
            {"operationName": "rootSpan", "startTime": 200, "duration": 1},
            {"operationName": "StartVM", "startTime": 210, "duration": 20},
            {"operationName": "connect", "startTime": 240, "duration": 5},
        ]

        with self.assertLogs(level="WARNING") as logs:
            timestamps = kube_kata.get_kata_period_timestamps([incomplete_trace, complete_trace])

        self.assertEqual(timestamps, [[100, 110, 130, 145, 163]])
        self.assertIn("Skipped 1 incomplete Kata trace", "\n".join(logs.output))

    def test_kube_kata_timestamps_fail_when_no_complete_jaeger_trace_exists(self):
        traces = [
            [
                {"operationName": "rootSpan", "startTime": 100, "duration": 1},
                {"operationName": "connect", "startTime": 140, "duration": 5},
            ]
        ]

        with self.assertRaises(RuntimeError) as exc:
            kube_kata.get_kata_period_timestamps(traces)

        self.assertIn("No complete Kata traces", str(exc.exception))

    def test_kube_kata_timestamps_retry_until_expected_rows_are_available(self):
        config = {
            "mode": "cloud",
            "cloud_ssh": ["ubuntu@10.0.0.1", "ubuntu@10.0.0.2"],
            "infrastructure": {"cloud_nodes": 2, "edge_nodes": 0},
            "domains": {
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "empty-kata-pod",
                            "type": "empty_kata",
                            "config": {"applications_per_worker": 2},
                        }
                    ]
                }
            },
        }
        incomplete_trace = [
            {"operationName": "rootSpan", "startTime": 50, "duration": 1},
            {"operationName": "StartVM", "startTime": 60, "duration": 5},
        ]
        complete_trace_1 = [
            {"operationName": "rootSpan", "startTime": 100, "duration": 1},
            {"operationName": "StartVM", "startTime": 110, "duration": 20},
            {"operationName": "connect", "startTime": 140, "duration": 5},
            {"operationName": "ttrpc.StartContainer", "startTime": 150, "duration": 2},
            {"operationName": "ttrpc.StartContainer", "startTime": 160, "duration": 3},
        ]
        complete_trace_2 = [
            {"operationName": "rootSpan", "startTime": 200, "duration": 1},
            {"operationName": "StartVM", "startTime": 210, "duration": 20},
            {"operationName": "connect", "startTime": 240, "duration": 5},
            {"operationName": "ttrpc.StartContainer", "startTime": 250, "duration": 2},
            {"operationName": "ttrpc.StartContainer", "startTime": 260, "duration": 3},
        ]

        with mock.patch(
            "resource_manager.kube_kata.kube_kata._gather_kata_traces",
            side_effect=[
                [incomplete_trace, complete_trace_1],
                [incomplete_trace, complete_trace_1, complete_trace_2],
            ],
        ) as gather, mock.patch("resource_manager.kube_kata.kube_kata.time.sleep") as sleep:
            timestamps = kube_kata.get_kata_timestamps(config, _worker_output=None)

        self.assertEqual(
            timestamps,
            [
                [100, 110, 130, 145, 163],
                [200, 210, 230, 245, 263],
            ],
        )
        self.assertEqual(gather.call_count, 2)
        sleep.assert_called_once_with(15)

    def test_kube_kata_timestamps_retry_after_zero_complete_first_fetch(self):
        """A valid incomplete first fetch must reach the next bounded attempt."""
        config = _kata_trace_config()
        cache_trace = [{"operationName": "rootSpan", "startTime": 1, "duration": 1}]
        incomplete_trace = [
            {"operationName": "rootSpan", "startTime": 100, "duration": 1},
            {"operationName": "StartVM", "startTime": 110, "duration": 20},
        ]
        complete_trace = incomplete_trace + [
            {"operationName": "connect", "startTime": 140, "duration": 5},
            {"operationName": "ttrpc.StartContainer", "startTime": 150, "duration": 2},
            {"operationName": "ttrpc.StartContainer", "startTime": 160, "duration": 3},
        ]
        with mock.patch(
            "resource_manager.kube_kata.kube_kata._gather_kata_traces",
            side_effect=[[cache_trace, incomplete_trace], [cache_trace, complete_trace]],
        ) as gather, mock.patch("resource_manager.kube_kata.kube_kata.time.sleep") as sleep:
            timestamps = kube_kata.get_kata_timestamps(config, _worker_output=None)

        self.assertEqual(timestamps, [[100, 110, 130, 145, 163]])
        self.assertEqual(gather.call_args_list, [mock.call("10.0.0.2")] * 2)
        sleep.assert_called_once_with(15)

    def test_kube_kata_timestamps_exhaust_zero_complete_retries(self):
        """Zero complete traces exhaust twelve fetches before strict final parsing."""
        cache_trace = [{"operationName": "rootSpan", "startTime": 1, "duration": 1}]
        incomplete_trace = [{"operationName": "rootSpan", "startTime": 100, "duration": 1}]
        for remaining_traces in ([], [incomplete_trace]):
            with self.subTest(remaining_traces=remaining_traces), mock.patch(
                "resource_manager.kube_kata.kube_kata._gather_kata_traces",
                return_value=[cache_trace] + remaining_traces,
            ) as gather, mock.patch("resource_manager.kube_kata.kube_kata.time.sleep") as sleep:
                with self.assertRaisesRegex(RuntimeError, "No complete Kata traces"):
                    kube_kata.get_kata_timestamps(_kata_trace_config(), _worker_output=None)
                self.assertEqual(gather.call_args_list, [mock.call("10.0.0.2")] * 12)
                self.assertEqual(sleep.call_args_list, [mock.call(15)] * 11)

    def test_kube_kata_parser_empty_results_require_explicit_opt_in(self):
        """The default parser remains strict for empty and incomplete valid input."""
        incomplete_trace = [{"operationName": "rootSpan", "startTime": 100, "duration": 1}]
        for traces in ([], [incomplete_trace]):
            with self.subTest(traces=traces):
                with self.assertRaisesRegex(RuntimeError, "No complete Kata traces"):
                    kube_kata.get_kata_period_timestamps(traces, log_incomplete=False)
                self.assertEqual(kube_kata.get_kata_period_timestamps(
                    traces, log_incomplete=False, allow_empty=True,
                ), [])

    def test_kube_kata_parser_opt_in_preserves_malformed_span_errors(self):
        """Opting into empty results must not hide malformed span failures."""
        for traces, error in (
            ([[{"startTime": 100}]], KeyError),
            ([[{"operationName": "rootSpan"}]], KeyError),
            ([[None]], TypeError),
            ([[{"operationName": "rootSpan", "startTime": 100},
               {"operationName": "StartVM", "startTime": 110, "duration": None}]], TypeError),
        ):
            with self.subTest(traces=traces):
                with self.assertRaises(error):
                    kube_kata.get_kata_period_timestamps(traces, allow_empty=True)

    def test_kube_kata_timestamps_keep_fetch_and_data_failures_fatal(self):
        """Real gathering and parsing must stop immediately on fatal responses."""
        cache_trace = {"spans": [{"operationName": "rootSpan", "startTime": 1}]}
        cases = [
            ("transport", None, RuntimeError, "Could not fetch Kata traces"),
            ("http", None, RuntimeError, "Could not fetch Kata traces"),
            ("json", None, RuntimeError, "invalid JSON"),
            ("missing data", {}, RuntimeError, "did not contain data"),
            ("malformed response", None, TypeError, ""),
            ("malformed data", {"data": None}, TypeError, ""),
            ("missing spans", {"data": [{}]}, KeyError, "spans"),
            ("malformed trace", {"data": [None]}, TypeError, ""),
            ("empty spans", {"data": [{"spans": []}]}, IndexError, ""),
            ("malformed span", {"data": [{"spans": [None]}]}, TypeError, ""),
            ("missing startTime", {"data": [{"spans": [{}]}]}, KeyError, "startTime"),
            ("missing operationName", {"data": [cache_trace, {"spans": [
                {"startTime": 100},
            ]}]}, KeyError, "operationName"),
            ("missing duration", {"data": [cache_trace, {"spans": [
                {"operationName": "rootSpan", "startTime": 100},
                {"operationName": "StartVM", "startTime": 110},
            ]}]}, KeyError, "duration"),
            ("malformed duration", {"data": [cache_trace, {"spans": [
                {"operationName": "rootSpan", "startTime": 100},
                {"operationName": "StartVM", "startTime": 110, "duration": None},
            ]}]}, TypeError, ""),
        ]
        for name, payload, error, diagnostic in cases:
            with self.subTest(name=name), mock.patch(
                "resource_manager.kube_kata.kube_kata.requests.get",
            ) as request, mock.patch("resource_manager.kube_kata.kube_kata.time.sleep") as sleep:
                response = request.return_value
                response.json.return_value = payload
                if name == "transport":
                    request.side_effect = kube_kata.requests.ConnectionError("connection refused")
                elif name == "http":
                    response.raise_for_status.side_effect = kube_kata.requests.HTTPError("HTTP 503")
                elif name == "json":
                    response.json.side_effect = ValueError("broken JSON")
                with self.assertRaises(error) as exc:
                    kube_kata.get_kata_timestamps(_kata_trace_config(), _worker_output=None)
                self.assertIn(diagnostic, str(exc.exception))
                if error is RuntimeError:
                    self.assertIn("http://10.0.0.2:16686/api/traces", str(exc.exception))
                request.assert_called_once_with(
                    "http://10.0.0.2:16686/api/traces?service=kata&operation=rootSpan&limit=10000",
                    timeout=600,
                )
                sleep.assert_not_called()

if __name__ == "__main__":
    unittest.main()
