"""Explicit instrumented Kubernetes 1.27 inputs and cloud placement."""

from input.configuration import validation_utils
from input.configuration.descriptor_discovery import (
    ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import local_oci_archive_path
from modules.software.kubecontrol.archive import IMAGE_ROLES
from modules.software.kubecontrol.node_artifact import resolve_option
from modules.software.kubernetes.descriptor import _placement_tags, _plan_actions, _plan_images
from modules.software.kubernetes.runtime_assets import FLANNEL_MANIFEST_SHA256, KUBE_IMAGE_SLOTS
from resource_manager import orchestrator_options


def _resolve_options(options, path, key):
    settings = (orchestrator_options.kubernetes_common_options(("v1.27.0",))
                + orchestrator_options.kube_deployment_options())
    allowed = {setting[0] for setting in settings} | {
        "image_pins", "flannel_manifest_sha256", "node_artifact",
    }
    validation_utils.fail_unknown_keys(path, key, options, allowed)
    resolved = {}
    for name, value_type, validate, _required, default in settings:
        value = options.get(name, default)
        if not isinstance(value, value_type) or not validate(value):
            validation_utils.fail(path, f"{key}.{name}", "invalid kubecontrol option")
        resolved[name] = value
    pins = resolve_image_pins(options.get("image_pins"), path, f"{key}.image_pins",
                              {slot[0] for slot in KUBE_IMAGE_SLOTS})
    for role, repository, _tag, _controller in KUBE_IMAGE_SLOTS:
        source = pins[role]["source_ref"]
        if role in IMAGE_ROLES:
            valid = local_oci_archive_path(source) is not None
            message = "requires an explicit local OCI archive pin"
        else:
            valid = source.partition("@")[0] == f"registry.k8s.io/{repository}"
            message = f"expected stock Kubernetes repository registry.k8s.io/{repository}"
        if not valid:
            validation_utils.fail(path, f"{key}.image_pins.{role}.source_ref", message)
    resolved["image_pins"] = pins
    if options.get("flannel_manifest_sha256", FLANNEL_MANIFEST_SHA256) != FLANNEL_MANIFEST_SHA256:
        validation_utils.fail(path, f"{key}.flannel_manifest_sha256", "unexpected release hash")
    resolved["flannel_manifest_sha256"] = FLANNEL_MANIFEST_SHA256
    try:
        resolved["node_artifact"] = resolve_option(options.get("node_artifact"))
    except ValueError as error:
        validation_utils.fail(path, f"{key}.node_artifact", str(error))
    return resolved


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE,
    "kubecontrol",
    software_role="orchestrator",
    provides=("orchestrator.kubernetes", "capability.observability_host"),
    resolve_options=_resolve_options,
    placement_tags=_placement_tags,
    plan_actions=_plan_actions,
    plan_images=_plan_images,
)
