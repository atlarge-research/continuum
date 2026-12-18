"""Image requirements by module, stage, target tier and version."""

import unittest
from unittest import mock

from infrastructure import image_registry as image_registry_module
from input.configuration import module_registry
from tests.unit.image_fixtures import none_software_domain


class ImageRequirementInputTests(unittest.TestCase):
    """Validate and normalize already selected image requirements."""

    def test_get_prefetch_requirements_requires_prefetch_key(self):
        with self.assertRaises(SystemExit):
            image_registry_module.get_prefetch_requirements({})

    def test_get_prefetch_requirements_rejects_non_list_payload(self):
        with self.assertRaises(SystemExit):
            image_registry_module.get_prefetch_requirements({"prefetch_image_requirements": {}})

    def test_get_prefetch_requirements_rejects_non_mapping_entry(self):
        with self.assertRaises(SystemExit):
            image_registry_module.get_prefetch_requirements({"prefetch_image_requirements": [1]})

    def test_get_prefetch_requirements_rejects_empty_owners(self):
        config = {
            "prefetch_image_requirements": [
                {
                    "source_ref": "registry.example/repo:latest",
                    "local_name": "repo:latest",
                    "owners": [],
                    "tier_targets": ["cloud"],
                }
            ]
        }
        with self.assertRaises(SystemExit):
            image_registry_module.get_prefetch_requirements(config)

    def test_get_prefetch_requirements_normalizes_and_dedupes_values(self):
        config = {
            "prefetch_image_requirements": [
                {
                    "source_ref": " registry.example/repo:latest ",
                    "local_name": " repo:latest ",
                    "owners": [" software.module:a ", "software.module:a", "benchmark.stage:s1"],
                    "tier_targets": [" cloud ", "endpoint", "cloud"],
                }
            ]
        }

        requirements = image_registry_module.get_prefetch_requirements(config)
        self.assertEqual(
            requirements,
            [
                {
                    "source_ref": "registry.example/repo:latest",
                    "local_name": "repo:latest",
                    "owners": ["benchmark.stage:s1", "software.module:a"],
                    "tier_targets": ["cloud", "endpoint"],
                }
            ],
        )


class ImageRequirementTests(unittest.TestCase):
    """Resolve the exact images and owners for the selected modules and stages."""

    def test_resolve_prefetch_requirements_defaults_to_empty(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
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
            "normalized": {"infrastructure": {"resources": []}},
        }
        requirements = image_registry_module.resolve_prefetch_requirements(config)
        self.assertEqual(requirements, [])
        self.assertEqual(config.get("prefetch_image_requirements"), [])

    def test_resolve_prefetch_requirements_rejects_missing_resolved_vm_ids(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "addon-a",
                            "type": "synthetic_addon",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }

        with mock.patch(
            "input.configuration.module_registry.get_spec",
            return_value=module_registry.ModuleSpec(
                scope="addon",
                image_catalog_refs=("catalog.shared",),
            ),
        ), mock.patch.dict(
            "input.configuration.image_requirements._IMAGE_CATALOG",
            {"catalog.shared": "registry.example/shared-repo:latest"},
            clear=True,
        ):
            with self.assertRaises(SystemExit):
                image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_rejects_unknown_resolved_vm_id(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "addon-a",
                            "type": "synthetic_addon",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [99],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }

        with mock.patch(
            "input.configuration.module_registry.get_spec",
            return_value=module_registry.ModuleSpec(
                scope="addon",
                image_catalog_refs=("catalog.shared",),
            ),
        ), mock.patch.dict(
            "input.configuration.image_requirements._IMAGE_CATALOG",
            {"catalog.shared": "registry.example/shared-repo:latest"},
            clear=True,
        ):
            with self.assertRaises(SystemExit):
                image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_rejects_unknown_module_type(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "unknown-main",
                            "type": "unknown-module",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }

        with self.assertRaises(SystemExit):
            image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_rejects_malformed_resource_record(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "none-main",
                            "type": "none",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {"infrastructure": {"resources": [1]}},
        }

        with self.assertRaises(SystemExit):
            image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_kubecontrol_control_plane_images(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "kubecontrol-main",
                            "type": "kubecontrol",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {"kube_version": "v1.24.0"},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }

        requirements = image_registry_module.resolve_prefetch_requirements(config)
        self.assertEqual(len(requirements), 7)
        sources = [entry["source_ref"] for entry in requirements]
        self.assertIn("redplanet00/kube-apiserver:v1.24.0", sources)
        self.assertIn("redplanet00/etcd:3.5.3-0", sources)
        self.assertIn("redplanet00/coredns:v1.8.6", sources)
        self.assertIn("redplanet00/pause:3.7", sources)
        for entry in requirements:
            self.assertEqual(entry["owners"], ["software.module:kubecontrol-main"])
            self.assertEqual(entry["tier_targets"], ["cloud"])

    def test_resolve_prefetch_requirements_rejects_unsupported_kube_version(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "kubecontrol-main",
                            "type": "kubecontrol",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {"kube_version": "v9.99.0"},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }

        with self.assertRaises(SystemExit):
            image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_rejects_missing_kube_version(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "kubecontrol-main",
                            "type": "kubecontrol",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }

        with self.assertRaises(SystemExit):
            image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_is_deduplicated_and_deterministic(self):
        config = {
            "domains": {
                "run": {"targets": ["software"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "addon-a",
                            "type": "synthetic_addon",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        },
                        {
                            "id": "addon-b",
                            "type": "observability",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        },
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }

        original_get_spec = module_registry.get_spec

        def patched_get_spec(module_type):
            if module_type in {"synthetic_addon", "observability"}:
                return module_registry.ModuleSpec(
                    scope="addon",
                    image_catalog_refs=("catalog.shared",),
                )
            return original_get_spec(module_type)

        with mock.patch(
            "input.configuration.module_registry.get_spec",
            side_effect=patched_get_spec,
        ), mock.patch.dict(
            "input.configuration.image_requirements._IMAGE_CATALOG",
            {"catalog.shared": "registry.example/shared-repo:latest"},
            clear=True,
        ):
            requirements = image_registry_module.resolve_prefetch_requirements(config)

        self.assertEqual(len(requirements), 1)
        self.assertEqual(requirements[0]["source_ref"], "registry.example/shared-repo:latest")
        self.assertEqual(requirements[0]["owners"], ["software.module:addon-a", "software.module:addon-b"])
        self.assertEqual(requirements[0]["tier_targets"], ["cloud"])

    def test_resolve_prefetch_requirements_ignores_software_when_not_targeted(self):
        config = {
            "domains": {
                "run": {"targets": ["infrastructure"], "registry_refresh": "all"},
                "software": {
                    "modules": [
                        {
                            "id": "addon-a",
                            "type": "synthetic_addon",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }
        with mock.patch(
            "input.configuration.module_registry.get_spec",
            return_value=module_registry.ModuleSpec(
                scope="addon",
                image_catalog_refs=("catalog.shared",),
            ),
        ), mock.patch.dict(
            "input.configuration.image_requirements._IMAGE_CATALOG",
            {"catalog.shared": "registry.example/shared-repo:latest"},
            clear=True,
        ):
            requirements = image_registry_module.resolve_prefetch_requirements(config)
        self.assertEqual(requirements, [])

    def test_resolve_prefetch_requirements_unknown_stage_type_fails_fast(self):
        config = {
            "domains": {
                "run": {"targets": ["application"], "registry_refresh": "missing"},
                "software": none_software_domain(),
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "stage-1",
                            "type": "unknown-stage-type",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }
        with self.assertRaises(SystemExit):
            image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_application_target_requires_pipeline(self):
        config = {
            "domains": {
                "run": {"targets": ["application"], "registry_refresh": "missing"},
                "software": none_software_domain(),
            },
            "normalized": {"infrastructure": {"resources": []}},
        }
        with self.assertRaises(SystemExit):
            image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_builtin_empty_stage_mapping(self):
        config = {
            "domains": {
                "run": {"targets": ["application"], "registry_refresh": "missing"},
                "software": none_software_domain(),
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "stage-empty",
                            "type": "empty",
                            "assign_to": {"match": {"cluster": "endpoint-1"}},
                            "resolved_vm_ids": [2],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 2, "tags": {"tier": "endpoint", "cluster": "endpoint-1"}}
                    ]
                }
            },
        }
        requirements = image_registry_module.resolve_prefetch_requirements(config)
        self.assertEqual(len(requirements), 1)
        self.assertEqual(requirements[0]["source_ref"], "redplanet00/kubeedge-applications:empty")
        self.assertEqual(requirements[0]["owners"], ["benchmark.stage:stage-empty"])
        self.assertEqual(requirements[0]["tier_targets"], ["endpoint"])

    def test_resolve_prefetch_requirements_builtin_image_classification_stage_mapping(self):
        config = {
            "domains": {
                "run": {"targets": ["application"], "registry_refresh": "missing"},
                "software": none_software_domain(),
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "stage-ic",
                            "type": "image_classification",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }
        requirements = image_registry_module.resolve_prefetch_requirements(config)
        self.assertEqual(len(requirements), 3)
        self.assertEqual(
            [entry["source_ref"] for entry in requirements],
            sorted(entry["source_ref"] for entry in requirements),
        )
        self.assertIn(
            "redplanet00/kubeedge-applications:image_classification_combined",
            [entry["source_ref"] for entry in requirements],
        )
        self.assertIn(
            "redplanet00/kubeedge-applications:image_classification_publisher",
            [entry["source_ref"] for entry in requirements],
        )
        self.assertIn(
            "redplanet00/kubeedge-applications:image_classification_subscriber",
            [entry["source_ref"] for entry in requirements],
        )
        self.assertNotIn(
            "redplanet00/kubeedge-applications:image_classification_publisher_serverless",
            [entry["source_ref"] for entry in requirements],
        )
        for entry in requirements:
            self.assertEqual(entry["owners"], ["benchmark.stage:stage-ic"])
            self.assertEqual(entry["tier_targets"], ["cloud"])

    def test_resolve_prefetch_requirements_image_classification_with_openfaas(self):
        config = {
            "domains": {
                "run": {"targets": ["application"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "openfaas-main",
                            "type": "openfaas",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "stage-ic",
                            "type": "image_classification",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}}
                    ]
                }
            },
        }
        with self.assertRaises(SystemExit):
            image_registry_module.resolve_prefetch_requirements(config)

    def test_resolve_prefetch_requirements_includes_stage_images_when_mapped(self):
        config = {
            "domains": {
                "run": {"targets": ["application"], "registry_refresh": "missing"},
                "software": none_software_domain(),
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "stage-1",
                            "type": "generator",
                            "assign_to": {"match": {"cluster": "edge-1"}},
                            "resolved_vm_ids": [2],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 2, "tags": {"tier": "edge", "cluster": "edge-1"}}
                    ]
                }
            },
        }
        with mock.patch.dict(
            "input.configuration.image_requirements._STAGE_IMAGE_CATALOG",
            {"generator": ("catalog.stage",)},
            clear=True,
        ), mock.patch.dict(
            "input.configuration.image_requirements._IMAGE_CATALOG",
            {"catalog.stage": "registry.example/stage-repo:v1"},
            clear=True,
        ):
            requirements = image_registry_module.resolve_prefetch_requirements(config)

        self.assertEqual(len(requirements), 1)
        self.assertEqual(requirements[0]["source_ref"], "registry.example/stage-repo:v1")
        self.assertEqual(requirements[0]["owners"], ["benchmark.stage:stage-1"])
        self.assertEqual(requirements[0]["tier_targets"], ["edge"])

    def test_resolve_prefetch_requirements_dedupes_shared_module_and_stage_images(self):
        config = {
            "domains": {
                "run": {"targets": ["application"], "registry_refresh": "missing"},
                "software": {
                    "modules": [
                        {
                            "id": "addon-a",
                            "type": "synthetic_addon",
                            "assign_to": {"match": {"cluster": "cloud-1"}},
                            "resolved_vm_ids": [1],
                            "config": {},
                        }
                    ]
                },
                "benchmark": {
                    "pipeline": [
                        {
                            "id": "stage-1",
                            "type": "generator",
                            "assign_to": {"match": {"cluster": "endpoint-1"}},
                            "resolved_vm_ids": [2],
                            "config": {},
                        }
                    ]
                },
            },
            "normalized": {
                "infrastructure": {
                    "resources": [
                        {"vm_id": 1, "tags": {"tier": "cloud", "cluster": "cloud-1"}},
                        {"vm_id": 2, "tags": {"tier": "endpoint", "cluster": "endpoint-1"}},
                    ]
                }
            },
        }

        original_get_spec = module_registry.get_spec

        def patched_get_spec(module_type):
            if module_type == "synthetic_addon":
                return module_registry.ModuleSpec(
                    scope="addon",
                    image_catalog_refs=("catalog.shared",),
                )
            return original_get_spec(module_type)

        with mock.patch(
            "input.configuration.module_registry.get_spec",
            side_effect=patched_get_spec,
        ), mock.patch.dict(
            "input.configuration.image_requirements._STAGE_IMAGE_CATALOG",
            {"generator": ("catalog.shared",)},
            clear=True,
        ), mock.patch.dict(
            "input.configuration.image_requirements._IMAGE_CATALOG",
            {"catalog.shared": "registry.example/shared-repo:latest"},
            clear=True,
        ):
            requirements = image_registry_module.resolve_prefetch_requirements(config)

        self.assertEqual(len(requirements), 1)
        self.assertEqual(requirements[0]["source_ref"], "registry.example/shared-repo:latest")
        self.assertEqual(
            requirements[0]["owners"],
            ["benchmark.stage:stage-1", "software.module:addon-a"],
        )
        self.assertEqual(requirements[0]["tier_targets"], ["cloud", "endpoint"])
