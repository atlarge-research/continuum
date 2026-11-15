"""Kubernetes configuration and placement descriptor."""

from input.configuration import validation_utils
from input.configuration.descriptor_discovery import (
    ModuleDescriptor,
    ModuleKind,
    resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.software.kubernetes.runtime_assets import (
    FLANNEL_MANIFEST_SHA256,
    FLANNEL_PINS,
    KUBE_IMAGE_SLOTS,
    image_slots,
)
from modules.software.kubernetes.cri_profile import resolve_option
from resource_manager import orchestrator_options
from resource_manager.owned_plan import PlaybookAction


# Slot, stock repository path, kubeadm alias tag override, controller-only.
def _resolve_options(options, path, key):
    settings = (
        orchestrator_options.kubernetes_common_options(("v1.27.0", "v1.35.0"))
        + orchestrator_options.kube_deployment_options()
    )
    allowed = {setting[0] for setting in settings} | {
        "image_pins", "flannel_manifest_sha256", "cri_profile",
    }
    validation_utils.fail_unknown_keys(path, key, options, allowed)
    resolved = {}
    for name, value_type, validate, _required, default in settings:
        value = options.get(name, default)
        if not isinstance(value, value_type) or not validate(value):
            validation_utils.fail(path, f"{key}.{name}", f"invalid Kubernetes option {value!r}")
        resolved[name] = value
    if resolved["kube_version"] == "v1.35.0" and "image_pins" not in options:
        validation_utils.fail(path, f"{key}.image_pins", "modern Kubernetes requires explicit pins")
    if "image_pins" in options:
        pins = resolve_image_pins(
            options["image_pins"], path, f"{key}.image_pins",
            {slot[0] for slot in KUBE_IMAGE_SLOTS},
        )
        for role, repository, _tag, _controller_only in KUBE_IMAGE_SLOTS:
            expected_repository = f"registry.k8s.io/{repository}"
            if pins[role]["source_ref"].partition("@")[0] != expected_repository:
                validation_utils.fail(
                    path, f"{key}.image_pins.{role}.source_ref",
                    f"expected stock Kubernetes repository {expected_repository}",
                )
        resolved["image_pins"] = pins
        if (
            options.get("flannel_manifest_sha256", FLANNEL_MANIFEST_SHA256)
            != FLANNEL_MANIFEST_SHA256
        ):
            validation_utils.fail(path, f"{key}.flannel_manifest_sha256", "unexpected release hash")
        resolved["flannel_manifest_sha256"] = FLANNEL_MANIFEST_SHA256
    elif "flannel_manifest_sha256" in options:
        validation_utils.fail(path, f"{key}.flannel_manifest_sha256", "requires stock image pins")
    if "cri_profile" in options:
        if "image_pins" not in resolved:
            validation_utils.fail(path, f"{key}.cri_profile", "requires stock image pins")
        resolved["cri_profile"] = resolve_option(options["cri_profile"])
    return resolved


def _placement_tags(resources, _options):
    if any(vm.tier != "cloud" for vm in resources):
        raise ValueError("Kubernetes requires cloud VM assignments")
    return {
        vm.vm_id: {"role": "controller" if index == 0 else "worker"}
        for index, vm in enumerate(resources)
    }


def _plan_actions(selection, _resources):
    cluster = (
        PlaybookAction(
            "playbooks/resource_manager/k8s_cluster.yml",
            selection.assigned_vm_ids,
        ),
    )
    if "image_pins" not in selection.config:
        return cluster
    return (
        PlaybookAction(
            ("modules/software/kubernetes/modern_registry.yml"
             if selection.config["kube_version"] == "v1.35.0"
             else "playbooks/resource_manager/k8s_registry.yml"), selection.assigned_vm_ids,
            {"flannel_manifest_sha256": selection.config["flannel_manifest_sha256"]},
        ),
        *cluster,
    )


def _plan_images(selection, owner, resources, _actions):
    pins = selection.config.get("image_pins")
    if pins is None:
        return ()
    controllers = tuple(vm.vm_id for vm in resources if vm.tags.get("role") == "controller")
    if not controllers:
        raise ValueError(f"{owner}: pinned Kubernetes images require a planned controller")
    nodes = tuple(vm.vm_id for vm in resources)
    version = selection.config["kube_version"]
    return tuple(
        ImageDeclaration(
            owner, role, pins[role]["source_ref"], f"{role}:{tag or version}",
            controllers if controller_only else nodes, "linux/amd64",
            pins[role]["config_digest"],
        )
        for role, _repository, tag, controller_only in image_slots(version)
    ) + tuple(
        ImageDeclaration(
            owner, role, f"{tag.rsplit(':', 1)[0]}@{leaf}", role,
            nodes, "linux/amd64", config_digest,
        )
        for role, tag, leaf, config_digest in FLANNEL_PINS
    )


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE,
    "kubernetes",
    software_role="orchestrator",
    provides=("orchestrator.kubernetes", "capability.observability_host"),
    resolve_options=_resolve_options,
    placement_tags=_placement_tags,
    plan_actions=_plan_actions,
    plan_images=_plan_images,
)
