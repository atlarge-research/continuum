"""QEMU base cache and software inputs shared by image tests."""

import json
import pathlib
from unittest import mock

from infrastructure.qemu import qemu as qemu_module


RAW_BASE_NAME = "base_cloud_none_np1_mm0_0_continuum-smoke"


def cache_protocol(payload):
    """Return one successful owner response in the current helper protocol."""
    response = dict(payload)
    response["protocol"] = qemu_module._CACHE_PROTOCOL
    return [([json.dumps(response, sort_keys=True)], [])]


def base_config(base_path):
    """Describe a cloud base image with no prefetched images."""
    return {
        "base": str(pathlib.Path(__file__).parents[2]),
        "home": base_path,
        "mode": "cloud",
        "ssh_pinned_host_keys": True,
        "qemu_base_recipes": {RAW_BASE_NAME: qemu_module.BaseRecipe((), {})},
        "prefetch_image_requirements": [],
        "infrastructure": {
            "base_path": base_path,
            "wireless_network_preset": "",
        },
    }


def base_machine(is_local=True, raw_base_name=None):
    """Create one mock cache owner with a named cloud controller base."""
    raw_base_name = raw_base_name or RAW_BASE_NAME
    machine = mock.Mock()
    machine.is_local = is_local
    machine.name = "local" if is_local else "owner@example host"
    machine.name_sanitized = "localhost" if is_local else "owner_example_host"
    machine.base_names = [raw_base_name]
    machine.base_ips = ["192.0.2.20"]
    machine.cloud_controller = 0
    machine.clouds = 1
    machine.edges = 0
    machine.endpoints = 0
    return machine


def none_software_domain():
    """Select a software-free cloud fixture."""
    return {
        "modules": [
            {
                "id": "none-main",
                "type": "none",
                "assign_to": {"match": {"cluster": "cloud-1"}},
                "resolved_vm_ids": [1],
                "config": {},
            }
        ]
    }
