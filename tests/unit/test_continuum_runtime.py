"""Runtime target resolution, module loading and addon compatibility."""

import argparse
import contextlib
import io
import pathlib
import tempfile
import unittest
from unittest import mock

from infrastructure import ansible as infrastructure_ansible
from infrastructure import orchestration_schema
from input.configuration import (
    module_registry,
    runtime_module_loader,
    runtime_option_validation,
    runtime_phase_targets,
)


class RuntimeTargetResolutionTests(unittest.TestCase):
    def test_canonical_infrastructure_only_groups_use_the_parsed_base_tier(self):
        from tests.unit.test_qemu_runtime import _experiment
        from modules.infrastructure.qemu import runtime
        from modules.infrastructure.qemu.placement import HostCapacity
        with tempfile.TemporaryDirectory() as directory:
            launch = runtime.plan(
                _experiment(pathlib.Path(directory) / "allocation"),
                (HostCapacity("local", (1, 2)),), repo_root=pathlib.Path(__file__).resolve().parents[2],
                username="edge_cloud_operator",
            )
            pathlib.Path(launch.config["tmp_dir"]).mkdir(parents=True)
            infrastructure_ansible.create_inventory_vm(
                launch.config, (launch.owner,), placement_backed=True,
            )
            inventory = (pathlib.Path(launch.config["tmp_dir"]) / "inventory_vms").read_text()
            self.assertIn("[base_cloud]", inventory)
            self.assertNotIn("[base_edge]", inventory)
            self.assertNotIn("kubeversion", inventory)

    def test_resolve_targets_infrastructure_only(self):
        config = {"domains": {"run": {"targets": ["infrastructure"]}}}
        self.assertEqual(runtime_phase_targets.resolve_runtime_targets(config), (True, False, False))

    def test_resolve_targets_software_only_without_infrastructure(self):
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {"run": {"targets": ["software"]}},
        }
        self.assertEqual(runtime_phase_targets.resolve_runtime_targets(config), (False, True, False))

    def test_resolve_targets_application_supported(self):
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {"run": {"targets": ["application"]}},
        }
        self.assertEqual(runtime_phase_targets.resolve_runtime_targets(config), (False, False, True))

    def test_resolve_targets_rejects_fresh_application_without_software(self):
        for targets in (
            ["infrastructure", "application"],
            ["application", "infrastructure"],
        ):
            with self.subTest(targets=targets):
                config = {"domains": {"run": {"targets": targets}}}
                with self.assertRaisesRegex(
                    ValueError,
                    r"domains\.run\.targets: fresh application execution requires the software phase",
                ):
                    runtime_phase_targets.resolve_runtime_targets(config)

    def test_resolve_targets_preserves_valid_fresh_and_resume_combinations(self):
        cases = (
            (["infrastructure"], (True, False, False)),
            (["infrastructure", "software"], (True, True, False)),
            (["infrastructure", "software", "application"], (True, True, True)),
            (["software"], (False, True, False)),
            (["software", "application"], (False, True, True)),
            (["application"], (False, False, True)),
        )
        for targets, expected in cases:
            with self.subTest(targets=targets):
                config = {
                    "infrastructure": {"provider": "qemu"},
                    "domains": {"run": {"targets": targets}},
                }
                self.assertEqual(runtime_phase_targets.resolve_runtime_targets(config), expected)

    def test_resolve_targets_allows_only_qemu_resume_but_accepts_fresh_runs(self):
        for provider_name in ("aws", "gcp", "baremetal"):
            with self.subTest(provider=provider_name, mode="resume"):
                config = {
                    "infrastructure": {"provider": provider_name},
                    "domains": {"run": {"targets": ["software"]}},
                }
                with self.assertRaisesRegex(
                    ValueError, "does not support run.targets that skip infrastructure"
                ):
                    runtime_phase_targets.resolve_runtime_targets(config)

            with self.subTest(provider=provider_name, mode="fresh"):
                config["domains"]["run"]["targets"] = ["infrastructure", "software"]
                self.assertEqual(
                    runtime_phase_targets.resolve_runtime_targets(config),
                    (True, True, False),
                )

        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {"run": {"targets": ["application"]}},
        }
        self.assertEqual(
            runtime_phase_targets.resolve_runtime_targets(config),
            (False, False, True),
        )

    def test_required_completed_phase_for_resume(self):
        self.assertIsNone(runtime_phase_targets.required_state_phase_for_targets(True, False, False))
        self.assertEqual(
            runtime_phase_targets.required_state_phase_for_targets(False, True, False),
            "infrastructure",
        )
        self.assertEqual(
            runtime_phase_targets.required_state_phase_for_targets(False, False, True),
            "software",
        )


class ContinuumMainApplicationPhaseTests(unittest.TestCase):
    class _FakeHostIpSocket:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def connect(self, _target):
            return None

        def getsockname(self):
            return ("192.168.1.104", 5000)

    class _FakeSocketModule:
        AF_INET = runtime_module_loader.socket_lib.AF_INET
        SOCK_DGRAM = runtime_module_loader.socket_lib.SOCK_DGRAM
        gaierror = runtime_module_loader.socket_lib.gaierror

        def __init__(self):
            self.socket_calls = 0

        def socket(self, *_args, **_kwargs):
            self.socket_calls += 1
            return ContinuumMainApplicationPhaseTests._FakeHostIpSocket()

    def test_apply_module_options_application_scope_defaults_primary_stage_config(self):
        parser = argparse.ArgumentParser(prog="apply-options-application")
        config = {
            "module": {
                "application": object(),
                "provider": False,
                "resource_manager": False,
            },
            "domains": {
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "bench-1",
                            "type": "image_classification",
                            "config": {
                                "frequency": 5,
                                "applications_per_worker": 1,
                                "application_worker_cpu": 0.5,
                                "application_worker_memory": 1.0,
                                "application_endpoint_cpu": 0.5,
                                "application_endpoint_memory": 1.0,
                            },
                        }
                    ]
                }
            },
        }

        with mock.patch("input.configuration.runtime_option_validation.application.add_options") as mock_add_options:
            mock_add_options.return_value = [
                ("frequency", int, lambda value: value >= 1, True, None),
                ("duration", int, lambda value: value >= 1, False, 300),
            ]

            runtime_option_validation.apply_module_options(parser, config)

        self.assertEqual(
            config["domains"]["benchmark"]["pipeline"][0]["config"],
            {
                "frequency": 5,
                "applications_per_worker": 1,
                "application_worker_cpu": 0.5,
                "application_worker_memory": 1.0,
                "application_endpoint_cpu": 0.5,
                "application_endpoint_memory": 1.0,
                "duration": 300,
            },
        )

    def test_runtime_option_float_overflow_uses_parser_error_boundary(self):
        parser = argparse.ArgumentParser(prog="apply-options-overflow")
        config = {
            "domains": {
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "bench-1",
                            "type": "image_classification",
                            "config": {"application_worker_cpu": 10**400},
                        }
                    ]
                }
            }
        }
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                runtime_option_validation._coerce_option_value(  # pylint: disable=protected-access
                    parser,
                    config,
                    "application",
                    "application_worker_cpu",
                    float,
                    10**400,
                )

        self.assertIn("application_worker_cpu", stderr.getvalue())
        self.assertIn("expected <class 'float'>", stderr.getvalue())

    def test_apply_module_options_application_scope_accepts_shared_stage_contract_keys(self):
        parser = argparse.ArgumentParser(prog="apply-options-application-shared")
        config = {
            "module": {
                "application": object(),
                "provider": False,
                "resource_manager": False,
            },
            "domains": {
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "bench-1",
                            "type": "image_classification",
                            "config": {
                                "frequency": 5,
                                "applications_per_worker": 1,
                                "application_worker_cpu": 1,
                                "application_worker_memory": 1.0,
                                "application_endpoint_cpu": 0.5,
                                "application_endpoint_memory": 1.0,
                            },
                        }
                    ]
                }
            },
        }

        with mock.patch("input.configuration.runtime_option_validation.application.add_options") as mock_add_options:
            mock_add_options.return_value = [
                ("frequency", int, lambda value: value >= 1, True, None),
                ("duration", int, lambda value: value >= 1, False, 300),
            ]

            runtime_option_validation.apply_module_options(parser, config)

        self.assertEqual(
            config["domains"]["benchmark"]["pipeline"][0]["config"],
            {
                "frequency": 5,
                "applications_per_worker": 1,
                "application_worker_cpu": 1.0,
                "application_worker_memory": 1.0,
                "application_endpoint_cpu": 0.5,
                "application_endpoint_memory": 1.0,
                "duration": 300,
            },
        )

    def test_apply_module_options_missing_application_scope_fails_fast(self):
        parser = argparse.ArgumentParser(prog="apply-options-application-missing")
        config = {
            "module": {
                "application": object(),
                "provider": False,
                "resource_manager": False,
            },
            "domains": {},
        }
        stderr = io.StringIO()
        with mock.patch("input.configuration.runtime_option_validation.application.add_options") as mock_add_options:
            mock_add_options.return_value = [
                ("frequency", int, lambda value: value >= 1, True, None),
            ]
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit):
                    runtime_option_validation.apply_module_options(parser, config)
        self.assertIn("domains.benchmark.pipeline[*].config", stderr.getvalue())

    def test_verify_options_application_scope_delegates_to_application_module(self):
        parser = argparse.ArgumentParser(prog="verify-options-application")
        config = {
            "module": {
                "application": object(),
                "provider": False,
                "resource_manager": False,
            },
            "domains": {
                "run": {"targets": ["application"]},
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "bench-1",
                            "type": "image_classification",
                            "config": {"frequency": 5, "duration": 300},
                        }
                    ]
                },
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {"cache_worker": False},
                        }
                    ]
                },
            },
            "infrastructure": {"endpoint_nodes": 1},
        }

        with mock.patch(
            "input.configuration.runtime_option_validation.application.verify_options"
        ) as mock_verify:
            with mock.patch(
                "input.configuration.runtime_option_validation.module_contract_validation.evaluate_module_contracts"
            ) as mock_evaluate:
                mock_evaluate.return_value = {"violations": []}
                runtime_option_validation.verify_options(parser, config)

        mock_verify.assert_called_once_with(parser, config)

    @mock.patch("input.configuration.runtime_option_validation.infrastructure.add_options")
    def test_apply_module_options_missing_provider_scope_fails_fast(self, mock_add_options):
        parser = argparse.ArgumentParser(prog="apply-options-provider-scope")
        mock_add_options.return_value = [("cpu_pin", bool, lambda value: isinstance(value, bool), False, False)]

        config = {
            "module": {
                "application": False,
                "provider": object(),
                "resource_manager": False,
            },
            "domains": {},
        }

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                runtime_option_validation.apply_module_options(parser, config)
        self.assertIn("Missing option scope domains.provider.config", stderr.getvalue())

    @mock.patch("input.configuration.runtime_option_validation.infrastructure.add_options")
    def test_apply_module_options_unknown_provider_option_fails_fast(self, mock_add_options):
        parser = argparse.ArgumentParser(prog="apply-options-provider-unknown")
        mock_add_options.return_value = []

        config = {
            "module": {
                "application": False,
                "provider": object(),
                "resource_manager": False,
            },
            "domains": {
                "provider": {
                    "config": {
                        "unexpected": "value",
                    }
                }
            },
        }

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                runtime_option_validation.apply_module_options(parser, config)
        self.assertIn("Unknown option(s) in domains.provider.config: unexpected", stderr.getvalue())

    @mock.patch("input.configuration.runtime_option_validation.infrastructure.add_options")
    def test_apply_module_options_accepts_core_provider_keys(self, mock_add_options):
        parser = argparse.ArgumentParser(prog="apply-options-provider-core")
        mock_add_options.return_value = []

        config = {
            "module": {
                "application": False,
                "provider": object(),
                "resource_manager": False,
            },
            "domains": {
                "provider": {
                    "config": {
                        "base_path": "/tmp/continuum",
                        "cpu_pin": False,
                        "ip": {"prefix": "192.168", "middle": 100, "middle_base": 90},
                    }
                }
            },
        }

        runtime_option_validation.apply_module_options(parser, config)

    @mock.patch("input.configuration.runtime_option_validation.resource_manager.add_options")
    def test_apply_module_options_missing_rm_scope_fails_fast(self, mock_add_options):
        parser = argparse.ArgumentParser(prog="apply-options-rm-scope")
        mock_add_options.return_value = [("runtime", str, lambda value: isinstance(value, str), False, "docker")]

        config = {
            "module": {
                "application": False,
                "provider": False,
                "resource_manager": object(),
            },
            "domains": {},
        }

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                runtime_option_validation.apply_module_options(parser, config)
        self.assertIn("Missing option scope domains.software.modules", stderr.getvalue())

    @mock.patch("input.configuration.runtime_option_validation.resource_manager.add_options")
    def test_apply_module_options_unknown_rm_option_fails_fast(self, mock_add_options):
        parser = argparse.ArgumentParser(prog="apply-options-rm-unknown")
        mock_add_options.return_value = []

        config = {
            "module": {
                "application": False,
                "provider": False,
                "resource_manager": object(),
            },
            "domains": {
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {"unexpected": True},
                        }
                    ]
                }
            },
        }

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                runtime_option_validation.apply_module_options(parser, config)
        self.assertIn("Unknown option(s) in domains.software.modules[0].config: unexpected", stderr.getvalue())

    def test_dynamic_import_invalid_provider_fails_cleanly(self):
        parser = argparse.ArgumentParser(prog="dynamic-import-provider")
        config = {
            "infrastructure": {"provider": "does-not-exist"},
            "domains": {"run": {"targets": ["infrastructure"]}},
        }
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                runtime_module_loader.dynamic_import(parser, config)
        self.assertIn("does-not-exist", stderr.getvalue())
        self.assertIn("does not have an implementation", stderr.getvalue())

    def test_dynamic_import_loads_application_module_and_sets_images(self):
        parser = argparse.ArgumentParser(prog="dynamic-import-application")
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {
                "run": {"targets": ["application"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "bench-1",
                            "type": "image_classification",
                            "config": {"frequency": 5, "duration": 300},
                        }
                    ]
                },
            },
        }

        runtime_module_loader.dynamic_import(parser, config)

        self.assertEqual(
            config["module"]["application"].__name__,
            "application.image_classification.image_classification",
        )
        self.assertEqual(
            config["images"]["worker"],
            "redplanet00/kubeedge-applications:image_classification_subscriber",
        )
        self.assertEqual(
            config["images"]["endpoint"],
            "redplanet00/kubeedge-applications:image_classification_publisher",
        )

    def test_dynamic_import_rejects_multi_stage_pipeline_before_config_mutation_or_import(self):
        parser = argparse.ArgumentParser(prog="dynamic-import-multi-stage")
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {
                "run": {"targets": ["application"]},
                "benchmark": {
                    "pipeline": [
                        {"id": "stage-1", "type": "publisher", "config": {}},
                        {"id": "stage-2", "type": "publisher", "config": {}},
                    ]
                },
            },
        }

        stderr = io.StringIO()
        with mock.patch.object(runtime_module_loader.importlib, "import_module") as import_module:
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit):
                    runtime_module_loader.dynamic_import(parser, config)

        self.assertIn("domains.benchmark.pipeline", stderr.getvalue())
        self.assertIn("exactly one executable stage", stderr.getvalue())
        self.assertIn("ordered multi-stage execution is not supported", stderr.getvalue())
        self.assertIn("found 2 stages", stderr.getvalue())
        self.assertNotIn("module", config)
        import_module.assert_not_called()

    def test_dynamic_import_tolerates_non_runtime_benchmark_stage_without_application_module(self):
        parser = argparse.ArgumentParser(prog="dynamic-import-application-optional")
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {
                "run": {"targets": ["application"]},
                "software": {
                    "modules": [
                        {
                            "id": "none-main",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "bench-1",
                            "type": "publisher",
                            "config": {},
                        }
                    ]
                },
            },
        }

        runtime_module_loader.dynamic_import(parser, config)

        self.assertFalse(config["module"]["application"])
        self.assertNotIn("images", config)

    def test_dynamic_import_skips_resource_manager_for_plain_infra_only_stack(self):
        parser = argparse.ArgumentParser(prog="dynamic-import-infra-only-no-prep")
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {
                "run": {
                    "targets": ["infrastructure"],
                    "prepare_for_resume": False,
                },
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {"kube_version": "v1.27.0"},
                        }
                    ]
                },
            },
        }

        runtime_module_loader.dynamic_import(parser, config)

        self.assertFalse(config["module"]["resource_manager"])

    def test_dynamic_import_loads_resource_manager_for_infra_only_resume_prep_stack(self):
        parser = argparse.ArgumentParser(prog="dynamic-import-infra-only-rm")
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {
                "run": {
                    "targets": ["infrastructure"],
                    "prepare_for_resume": True,
                },
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {"kube_version": "v1.27.0"},
                        }
                    ]
                },
            },
        }

        runtime_module_loader.dynamic_import(parser, config)

        self.assertEqual(
            config["module"]["resource_manager"].__name__,
            "resource_manager.kubernetes.kubernetes",
        )

    def test_add_constants_skips_registry_for_plain_infra_only_stack(self):
        parser = argparse.ArgumentParser(prog="add-constants-infra-only-no-prep")
        config = {
            "infrastructure": {"provider": "qemu", "base_path": "/tmp/continuum-smoke"},
            "domains": {
                "run": {
                    "targets": ["infrastructure"],
                    "prepare_for_resume": False,
                },
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {"kube_version": "v1.27.0"},
                        }
                    ]
                },
            },
        }
        socket_module = self._FakeSocketModule()

        runtime_module_loader.dynamic_import(parser, config)
        runtime_module_loader.add_constants(parser, config, socket_module=socket_module)

        self.assertNotIn("registry", config)
        self.assertEqual(socket_module.socket_calls, 0)

    def test_add_constants_sets_registry_for_infra_only_resume_prep_stack(self):
        parser = argparse.ArgumentParser(prog="add-constants-infra-only-rm-registry")
        config = {
            "infrastructure": {"provider": "qemu", "base_path": "/tmp/continuum-smoke"},
            "domains": {
                "run": {
                    "targets": ["infrastructure"],
                    "prepare_for_resume": True,
                },
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {"kube_version": "v1.27.0"},
                        }
                    ]
                },
            },
        }
        socket_module = self._FakeSocketModule()

        runtime_module_loader.dynamic_import(parser, config)
        runtime_module_loader.add_constants(parser, config, socket_module=socket_module)

        self.assertEqual(config["registry"], "192.168.1.104:5000")
        self.assertEqual(socket_module.socket_calls, 1)

    def test_dynamic_import_keeps_none_orchestrator_unloaded_for_infra_only(self):
        parser = argparse.ArgumentParser(prog="dynamic-import-infra-only-none")
        config = {
            "infrastructure": {"provider": "qemu"},
            "domains": {
                "run": {
                    "targets": ["infrastructure"],
                    "prepare_for_resume": False,
                },
                "software": {
                    "modules": [
                        {
                            "id": "none-main",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }

        runtime_module_loader.dynamic_import(parser, config)

        self.assertFalse(config["module"]["resource_manager"])

    def test_add_constants_skips_registry_for_pure_infra_only_none_stack(self):
        parser = argparse.ArgumentParser(prog="add-constants-infra-only-none-registry")
        config = {
            "infrastructure": {"provider": "qemu", "base_path": "/tmp/continuum-smoke"},
            "domains": {
                "run": {
                    "targets": ["infrastructure"],
                    "prepare_for_resume": False,
                },
                "software": {
                    "modules": [
                        {
                            "id": "none-main",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        socket_module = self._FakeSocketModule()

        runtime_module_loader.dynamic_import(parser, config)
        runtime_module_loader.add_constants(parser, config, socket_module=socket_module)

        self.assertNotIn("registry", config)
        self.assertEqual(socket_module.socket_calls, 0)

    def test_add_constants_host_ip_lookup_failure_fails_cleanly(self):
        parser = argparse.ArgumentParser(prog="add-constants-host-ip")
        config = {"domains": {"run": {"targets": ["software"]}}}

        class FailingSocket:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def connect(self, _target):
                raise runtime_module_loader.socket_lib.gaierror("mock-no-ip")

        stderr = io.StringIO()
        with mock.patch(
            "input.configuration.runtime_module_loader.socket_lib.socket",
            return_value=FailingSocket(),
        ):
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit):
                    runtime_module_loader.add_constants(parser, config)

        self.assertIn("Could not get host ip with error", stderr.getvalue())
        self.assertIn("mock-no-ip", stderr.getvalue())

    def test_add_constants_host_ip_socket_permission_failure_fails_cleanly(self):
        parser = argparse.ArgumentParser(prog="add-constants-host-ip-permission")
        config = {"domains": {"run": {"targets": ["software"]}}}

        stderr = io.StringIO()
        with mock.patch(
            "input.configuration.runtime_module_loader.socket_lib.socket",
            side_effect=PermissionError("mock-permission-denied"),
        ):
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit):
                    runtime_module_loader.add_constants(parser, config)

        self.assertIn("Could not get host ip with error", stderr.getvalue())
        self.assertIn("mock-permission-denied", stderr.getvalue())

    def test_add_constants_places_ssh_key_under_base_path(self):
        parser = argparse.ArgumentParser(prog="add-constants-ssh-key")
        config = {
            "infrastructure": {"base_path": "/tmp/continuum-smoke"},
            "domains": {
                "run": {
                    "targets": ["infrastructure"],
                    "prepare_for_resume": False,
                }
            },
        }

        runtime_module_loader.add_constants(parser, config)

        self.assertEqual(
            config["ssh_key"],
            "/tmp/continuum-smoke/.continuum/ssh/id_rsa_continuum",
        )
        self.assertEqual(
            config["ssh_known_hosts_file"],
            "/tmp/continuum-smoke/.continuum/ssh/known_hosts",
        )

    def test_create_inventory_vm_infra_only_cloud_does_not_require_kube_version(self):
        config = {
            "mode": "cloud",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
                "provider": "qemu",
                "endpoint_nodes": 0,
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "infra-only",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=["10.0.0.10"],
            cloud_controller_ips=["192.168.122.10"],
            cloud_controller_names=["cloudcontroller0"],
            cloud_names=[],
            cloud_ips=[],
            edge_names=[],
            edge_ips=[],
            endpoint_names=[],
            endpoint_ips=[],
            base_ips=[],
            base_names=[],
        )

        with mock.patch("builtins.open", mock.mock_open()) as open_mock:
            infrastructure_ansible.create_inventory_vm(config, [machine])

        written = "".join(call.args[0] for call in open_mock().write.call_args_list)
        self.assertIn("continuum_home=/tmp/continuum-smoke/.continuum", written)
        self.assertIn("kubeversion=1.27.0", written)

    def test_create_inventory_vm_infra_only_cloud_allows_missing_controller_vm(self):
        config = {
            "mode": "cloud",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
                "provider": "qemu",
                "endpoint_nodes": 0,
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "infra-only",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=[],
            cloud_controller_ips=[],
            cloud_controller_names=[],
            cloud_names=["cloud0"],
            cloud_ips=["192.168.122.10"],
            edge_names=[],
            edge_ips=[],
            endpoint_names=[],
            endpoint_ips=[],
            base_ips=[],
            base_names=[],
        )

        with mock.patch("builtins.open", mock.mock_open()) as open_mock:
            infrastructure_ansible.create_inventory_vm(config, [machine])

        written = "".join(call.args[0] for call in open_mock().write.call_args_list)
        self.assertIn("[clouds]", written)
        self.assertIn("cloud0 ansible_connection=ssh", written)

    def test_create_inventory_vm_infra_only_cloud_maps_generic_base_into_base_cloud(self):
        config = {
            "mode": "cloud",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
                "provider": "qemu",
                "endpoint_nodes": 1,
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=["10.0.0.10"],
            cloud_controller_ips=["192.168.122.10"],
            cloud_controller_names=["cloudcontroller0"],
            cloud_names=["cloud0"],
            cloud_ips=["192.168.122.11"],
            edge_names=[],
            edge_ips=[],
            endpoint_names=["endpoint0"],
            endpoint_ips=["192.168.122.12"],
            base_ips=["192.168.90.2"],
            base_names=["base0_continuum-smoke"],
            cloud_controller=1,
            clouds=1,
            edges=0,
            endpoints=1,
        )

        with mock.patch("builtins.open", mock.mock_open()) as open_mock:
            infrastructure_ansible.create_inventory_vm(config, [machine])

        written = "".join(call.args[0] for call in open_mock().write.call_args_list)
        self.assertIn("[base_cloud]", written)
        self.assertIn(
            "base0_continuum-smoke ansible_connection=ssh ansible_host=192.168.90.2",
            written,
        )
        self.assertIn("kubeversion=1.27.0", written)

    def test_create_inventory_vm_shortens_long_base_login_user(self):
        long_base_name = "base_cloud_kubernetes_np1_mm0_0_continuum-smoke"
        expected_user = orchestration_schema.guest_login_name(long_base_name)
        config = {
            "mode": "cloud",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
                "provider": "qemu",
                "endpoint_nodes": 0,
            },
            "domains": {
                "run": {"targets": ["software"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {"kube_version": "v1.27.0"},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=["10.0.0.10"],
            cloud_controller_ips=["192.168.122.10"],
            cloud_controller_names=["cloudcontroller0"],
            cloud_names=["cloud0"],
            cloud_ips=["192.168.122.11"],
            edge_names=[],
            edge_ips=[],
            endpoint_names=[],
            endpoint_ips=[],
            base_ips=["192.168.90.2"],
            base_names=[long_base_name],
        )

        with mock.patch("builtins.open", mock.mock_open()) as open_mock:
            infrastructure_ansible.create_inventory_vm(config, [machine])

        written = "".join(call.args[0] for call in open_mock().write.call_args_list)
        self.assertIn("continuum_repo_root=", written)
        self.assertIn("continuum_resource_manager_type=kubernetes", written)
        self.assertIn(
            "%s ansible_connection=ssh ansible_host=192.168.90.2 ansible_user=%s username=%s"
            % (long_base_name, expected_user, expected_user),
            written,
        )

    def test_generate_group_vars_infra_only_cloud_uses_default_kube_version(self):
        config = {
            "mode": "cloud",
            "username": "tester",
            "ssh_key": "/tmp/id_rsa_continuum",
            "infrastructure": {
                "base_path": "/tmp/continuum-smoke",
            },
            "domains": {
                "run": {"targets": ["infrastructure"]},
                "software": {
                    "modules": [
                        {
                            "id": "infra-only",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
        }
        machine = mock.Mock(
            cloud_controller_ips_internal=[],
            cloud_controller_ips=[],
        )

        with tempfile.TemporaryDirectory() as tempdir:
            with mock.patch.object(infrastructure_ansible, "_write_group_vars") as write_mock:
                infrastructure_ansible.generate_group_vars(config, [machine], tempdir)

        all_vars = write_mock.call_args_list[0].args[1]
        self.assertEqual(all_vars["continuum_kubeversion"], "1.27.0")


class AddonCompatibilityTests(unittest.TestCase):
    def test_both_dispatchers_reject_standalone_mist_before_effects(self):
        from legacy.input.configuration import ini_parser

        for loader in (runtime_module_loader, ini_parser):
            with self.subTest(loader=loader.__name__):
                config = {"infrastructure": {"provider": "qemu", "infra_only": True},
                          "benchmark": {"resource_manager": "mist"},
                          "domains": {"run": {"targets": ["infrastructure"],
                                              "prepare_for_resume": False},
                                      "software": {"modules": [
                                          {"id": "old", "type": "mist", "config": {}}]}}}
                with (mock.patch.object(loader.importlib, "import_module") as load,
                      mock.patch.object(ini_parser.config_access, "workload_name", create=True)):
                    with contextlib.redirect_stderr(io.StringIO()) as stderr:
                        with self.assertRaises(SystemExit):
                            loader.dynamic_import(argparse.ArgumentParser(), config)
                self.assertIn("Standalone edge-tier Mist execution is retired", stderr.getvalue())
                load.assert_not_called()
                self.assertNotIn("module", config)

    def test_legacy_ini_rejects_standalone_mist_before_bootstrap(self):
        from legacy.input.configuration import ini_parser

        with tempfile.TemporaryDirectory() as temporary:
            source = pathlib.Path(temporary) / "historical.cfg"
            source.write_text("[benchmark]\nresource_manager = mist\n", encoding="utf-8")
            with mock.patch.object(ini_parser, "parse_infrastructure") as parse:
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit):
                        ini_parser.start(argparse.ArgumentParser(), str(source))
            self.assertIn("Standalone edge-tier Mist execution is retired", stderr.getvalue())
            parse.assert_not_called()

    def test_legacy_ini_rejects_deferred_provider_before_runtime_bootstrap(self):
        from legacy.input.configuration import ini_parser

        for provider in ("aws", "gcp", "baremetal"):
            with self.subTest(provider=provider):
                config = {"infrastructure": {"provider": provider, "infra_only": True}}
                parser = argparse.ArgumentParser()
                with (
                    mock.patch.object(ini_parser.importlib, "import_module") as load,
                    mock.patch.object(ini_parser.config_access, "orchestrator_name") as orchestrator,
                    mock.patch.object(ini_parser.config_access, "workload_name", create=True),
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                    self.assertRaises(SystemExit),
                ):
                    ini_parser.dynamic_import(parser, config)
                self.assertIn(f"Provider {provider} is deferred; use qemu", stderr.getvalue())
                load.assert_not_called()
                orchestrator.assert_not_called()
                self.assertNotIn("module", config)

    def test_legacy_ini_rejects_openfaas_before_loading_runtime(self):
        from legacy.input.configuration import ini_parser

        with tempfile.TemporaryDirectory() as temporary:
            source = pathlib.Path(temporary) / "retired.cfg"
            source.write_text("[execution_model]\nmodel = openfaas\n", encoding="utf-8")
            parser = argparse.ArgumentParser()
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit):
                    ini_parser.start(parser, str(source))
            self.assertIn("OpenFaaS execution is retired", stderr.getvalue())

    def _compat_error(self, config):
        parser = argparse.ArgumentParser(prog="addon-compat-test")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                runtime_option_validation.verify_addon_compatibility(parser, config)
        return stderr.getvalue()

    def test_endpoint_nodes_require_endpoint_runtime_capability(self):
        config = {
            "domains": {
                "run": {"targets": ["software"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
            "infrastructure": {"endpoint_nodes": 1},
        }
        stderr = self._compat_error(config)
        self.assertIn("Endpoint nodes require a software addon with endpoint-runtime capability", stderr)

    def test_endpoint_runtime_must_target_endpoint_resources(self):
        config = {
            "domains": {
                "run": {"targets": ["software"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                            "resolved_vm_ids": [1],
                        },
                        {
                            "id": "endpoint-runtime-main",
                            "type": "endpoint_runtime",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                            "resolved_vm_ids": [1],
                        },
                    ]
                },
            },
            "infrastructure": {"endpoint_nodes": 1},
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {
                            "vm_id": 1,
                            "cluster_id": "cloud-1",
                            "tier": "cloud",
                            "index_in_cluster": 0,
                            "tags": {"tier": "cloud", "cluster": "cloud-1"},
                        },
                        {
                            "vm_id": 2,
                            "cluster_id": "endpoint-1",
                            "tier": "endpoint",
                            "index_in_cluster": 0,
                            "tags": {"tier": "endpoint", "cluster": "endpoint-1"},
                        },
                    ]
                }
            },
        }
        stderr = self._compat_error(config)
        self.assertIn(
            "Endpoint runtime module endpoint-runtime-main (type=endpoint_runtime) "
            "must be assigned to endpoint resources",
            stderr,
        )

    def test_openfaas_is_retired(self):
        config = {
            "domains": {
                "run": {"targets": ["software"]},
                "software": {
                    "modules": [
                        {
                            "id": "kubeedge-main",
                            "type": "kubeedge",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        },
                        {
                            "id": "openfaas-main",
                            "type": "openfaas",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        },
                    ]
                },
            },
            "infrastructure": {"endpoint_nodes": 0},
        }
        stderr = self._compat_error(config)
        self.assertIn("OpenFaaS execution is retired", stderr)

    def test_observability_requires_supported_orchestrator_capability(self):
        config = {
            "domains": {
                "run": {"targets": ["software"]},
                "software": {
                    "modules": [
                        {
                            "id": "kubeedge-main",
                            "type": "kubeedge",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        },
                        {
                            "id": "obs-main",
                            "type": "observability",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        },
                    ]
                },
            },
            "infrastructure": {"endpoint_nodes": 0},
        }
        stderr = self._compat_error(config)
        self.assertIn("Observability addon requires orchestrator observability support", stderr)

    def test_exclusive_capability_collision_is_rejected(self):
        config = {
            "domains": {
                "run": {"targets": ["software"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        },
                        {
                            "id": "kubeedge-main",
                            "type": "kubeedge",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        },
                    ]
                },
            },
            "infrastructure": {"endpoint_nodes": 0},
        }
        stderr = self._compat_error(config)
        self.assertIn("capability slot.orchestrator is exclusive", stderr)
        self.assertIn("kubeedge-main", stderr)

    def test_conflict_capability_is_rejected(self):
        config = {
            "domains": {
                "run": {"targets": ["software"]},
                "software": {
                    "modules": [
                        {
                            "id": "k8s-main",
                            "type": "kubernetes",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        },
                        {
                            "id": "endpoint-runtime",
                            "type": "endpoint_runtime",
                            "assign_to": {"match": {"cluster": "endpoint-1"}},
                            "config": {},
                        },
                        {
                            "id": "obs-main",
                            "type": "observability",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        },
                    ]
                },
            },
            "infrastructure": {"endpoint_nodes": 0},
        }

        original_get_spec = module_registry.get_spec

        def patched_get_spec(module_type):
            if module_type == "endpoint_runtime":
                return module_registry.ModuleSpec(
                    scope="addon",
                    conflicts=("capability.synthetic",),
                )
            if module_type == "observability":
                return module_registry.ModuleSpec(
                    scope="addon",
                    provides=("capability.synthetic",),
                )
            return original_get_spec(module_type)

        with mock.patch(
            "input.configuration.module_registry.get_spec",
            side_effect=patched_get_spec,
        ):
            stderr = self._compat_error(config)

        self.assertIn(
            "Module endpoint-runtime (type=endpoint_runtime) conflicts with module obs-main "
            "via capability capability.synthetic",
            stderr,
        )


if __name__ == "__main__":
    unittest.main()
