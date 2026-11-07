"""Plan one finite, digest-pinned external workload on an assigned endpoint.

The argv strings are non-secret executable arguments retained in the resolved
lock and result inputs. Runtime execution is a separate implementation step.
"""

from pathlib import PurePosixPath
import unicodedata

from input.configuration import validation_utils
from input.configuration.descriptor_discovery import (
    CapabilityRequirement,
    ModuleDescriptor,
    ModuleKind,
    resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from resource_manager.owned_plan import ModuleInvocation


def _resolve_options(options, path, key):
    validation_utils.fail_unknown_keys(
        path, key, options, {"argv", "timeout_seconds", "image_pins"},
    )
    argv = options.get("argv")
    if (
        not isinstance(argv, list) or not 1 <= len(argv) <= 64
        or any(
            not isinstance(argument, str) or len(argument) > 4096
            or any(unicodedata.category(character) == "Cc" for character in argument)
            for argument in argv
        )
        or not PurePosixPath(argv[0]).is_absolute()
    ):
        validation_utils.fail(
            path, f"{key}.argv",
            "expected 1–64 non-secret arguments without controls and an absolute executable",
        )
    timeout = options.get("timeout_seconds")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 300:
        validation_utils.fail(path, f"{key}.timeout_seconds", "expected an integer from 1 to 300")
    pins = resolve_image_pins(
        options.get("image_pins"), path, f"{key}.image_pins", {"workload"},
    )
    return {"argv": list(argv), "timeout_seconds": timeout, "image_pins": pins}


def _plan_actions(selection, resources):
    assigned = set(selection.assigned_vm_ids)
    targets = tuple(
        vm.vm_id for vm in resources if vm.vm_id in assigned and vm.tier == "endpoint"
    )
    if len(targets) != 1 or set(targets) != assigned:
        raise ValueError(
            f"{selection.id}: ordinary workload requires exactly one assigned endpoint"
        )
    return (ModuleInvocation(targets),)


def _plan_images(selection, owner, resources, actions):
    del resources
    pin = selection.config["image_pins"]["workload"]
    return (ImageDeclaration(
        owner, "workload", pin["source_ref"], "ordinary-workload",
        actions[0].action.vm_ids, "linux/amd64", pin["config_digest"],
    ),)


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.BENCHMARK,
    "ordinary_workload",
    requires=(CapabilityRequirement("capability.endpoint_runtime", "assignment"),),
    resolve_options=_resolve_options,
    plan_actions=_plan_actions,
    plan_images=_plan_images,
)
