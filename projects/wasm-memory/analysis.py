"""Validate the shared R12 case catalog for memory and startup results."""

import json

from modules.benchmarks.analysis import encode, require, sha

PROVENANCE_SHA256 = "40eff6940bb80a16f7f7ebb49ba7700a433a2ce3ca3ad39bb9564d2ea0c255d7"
PLOT_RECOVERY_PROVENANCE_SHA256 = "e158d846357bd72ec5ceebbf4ca9b615f0dc78a299b29a715468d53e5ffd465e"
ARMS = ("crun-wamr", "crun-wasmtime", "crun-wasmer", "crun-wasmedge",
        "shim-wasmtime", "shim-wasmer", "shim-wasmedge", "crun-python", "runc-python")
SHAPE = {"provider": "qemu", "cloud_nodes": 2, "controller_nodes": 1, "worker_nodes": 1,
         "cores_per_VM": 8, "memory_GiB_per_VM": 100, "cloud_quota": "1.0", "cpu_pin": True,
         "Kubernetes": "1.27.0", "deployment": "pod", "containers_per_pod": 1,
         "historical_application_cpu": "0.015", "historical_application_memory": "0.2",
         "historical_sleep_seconds": 60}


def load_catalog(value):
    """Validate the selected matrix and return an independent copy."""
    expected = [
        {"id": f"r12-{arm}-pods{pods:03d}", "arm": arm, "pods": pods}
        for arm in ARMS for pods in (10, 100, 400)
    ]
    qualification = {"qualified": False, "runtime_ready": False, "scientific_qualified": False}
    try:
        require(value["schema_version"] == 1 and value["study"] == "R12"
                and value["project"] == "wasm-memory", "unsupported catalog")
        require(encode(value["shape"]) == encode(SHAPE), "selected shape or CPU pin differs")
        require(encode(value["cases"]) == encode(expected), "exact 27-case matrix required")
        require(
            sha(encode(value["provenance"])) in {
                PROVENANCE_SHA256, PLOT_RECOVERY_PROVENANCE_SHA256,
            },
            "recovered provenance differs",
        )
        require(encode(value["qualification"]) == encode(qualification), "catalog qualification")
        return json.loads(encode(value))
    except (KeyError, TypeError) as error:
        raise ValueError("missing catalog contract") from error
