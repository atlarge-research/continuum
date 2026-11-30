"""Maintained instrumented Kubernetes with explicit runc or Kata inputs.

This changed instrumentation/build cohort makes no historical equivalence claim.
"""

from input.configuration import validation_utils
from input.configuration.descriptor_discovery import (
    ModuleDescriptor, ModuleKind, resolve_image_pins,
)
from input.configuration.image_requirements import ImageDeclaration
from modules.software.kube_kata.artifact import resolve_clock_witness, resolve_option
from modules.software.kube_kata import metrics
from modules.software.kubecontrol import descriptor as kubecontrol
from modules.software.kubernetes import descriptor as kubernetes
from modules.software.kubernetes.runtime_assets import KUBE_IMAGE_SLOTS
from resource_manager.owned_plan import PlaybookAction

JAEGER_SOURCE = ("jaegertracing/all-in-one@sha256:"
                 "232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf")
JAEGER_CONFIG = "sha256:fff73fa2c692ad543c12e1a356e6f6783d60858430e08841eb3cccb04d8bf1f6"
KATA_PLAYBOOK = "modules/software/kube_kata/kata.yml"
KUBE_ROLES = frozenset(slot[0] for slot in KUBE_IMAGE_SLOTS)
POD_CAPACITY = {"max_pods": 500, "node_cidr_prefix": 22}


def _resolve_options(options, path, key):
    arm = options.get("runtime")
    filesystem = options.get("runtime_filesystem")
    if (arm, filesystem) not in (("runc", "overlayfs"), ("kata-qemu", "overlayfs"),
                                 ("kata-qemu", "devmapper"), ("kata-fc", "devmapper")):
        validation_utils.fail(path, key,
                              "supports runc/overlayfs, kata-qemu overlayfs/devmapper, "
                              "or kata-fc/devmapper")
    extra = {"runtime", "runtime_filesystem", "kata_artifact", "resource_metrics", "pod_capacity",
             "clock_witness"}
    base = {name: value for name, value in options.items() if name not in extra}
    roles = KUBE_ROLES | ({"jaeger"} if arm != "runc" else set())
    metrics_option = metrics.resolve_option(options['resource_metrics']) \
        if 'resource_metrics' in options else None
    if metrics_option is not None:
        roles |= {"metrics-server"}
    pins = resolve_image_pins(options.get("image_pins"), path, f"{key}.image_pins", roles)
    base["image_pins"] = {name: pin for name, pin in pins.items() if name in KUBE_ROLES}
    resolved = kubecontrol.DESCRIPTOR.resolve_options(base, path, key)
    resolved.update(runtime=arm, runtime_filesystem=filesystem)
    if "pod_capacity" in options:
        capacity = options["pod_capacity"]
        if (capacity != POD_CAPACITY
                or any(not isinstance(value, int) for value in capacity.values())):
            validation_utils.fail(path, f"{key}.pod_capacity", "requires max_pods 500 and CIDR /22")
        resolved["pod_capacity"] = POD_CAPACITY.copy()
    if arm != "runc":
        if pins["jaeger"] != {"source_ref": JAEGER_SOURCE, "config_digest": JAEGER_CONFIG}:
            validation_utils.fail(path, f"{key}.image_pins.jaeger", "requires pinned Jaeger 1.47")
        resolved["image_pins"] = pins
        resolved["kata_artifact"] = resolve_option(options.get("kata_artifact"))
    elif "kata_artifact" in options:
        validation_utils.fail(path, f"{key}.kata_artifact", "runc does not install Kata or Jaeger")
    if 'clock_witness' in options:
        if (arm, filesystem) != ('kata-qemu', 'overlayfs'):
            validation_utils.fail(path, key+'.clock_witness', 'requires Kata-QEMU overlayfs')
        resolved['clock_witness'] = resolve_clock_witness(options['clock_witness'])
    if metrics_option is not None:
        if metrics.r12_capture_pods(metrics_option) is not None and arm != 'runc':
            validation_utils.fail(path, f'{key}.resource_metrics', 'R12 capture requires runc')
        if metrics_option.get('r04_selection_capture') and (arm, filesystem) != (
                'kata-qemu', 'overlayfs'):
            validation_utils.fail(path, f'{key}.resource_metrics',
                                  'R04 capture requires Kata QEMU with overlayfs')
        pin = pins['metrics-server']
        try:
            metrics.validate_pin(pin['source_ref'], pin['config_digest'], metrics_option)
        except ValueError as error:
            validation_utils.fail(path, f'{key}.image_pins.metrics-server', str(error))
        resolved.update(resource_metrics=metrics_option, image_pins=pins)
    return resolved


def _placement_tags(resources, options):
    if len(resources) < 2:
        raise ValueError("Kata requires one cloud controller and at least one cloud worker")
    option = options.get('resource_metrics', {})
    if len(resources) != 2 and metrics.capture_path(option):
        raise ValueError('Private capture requires one cloud controller and one cloud worker')
    return kubernetes.DESCRIPTOR.placement_tags(resources, options)


def _plan_actions(selection, resources):
    actions = kubernetes.DESCRIPTOR.plan_actions(selection, resources)
    if selection.config["runtime"] != "runc":
        actions += (PlaybookAction(KATA_PLAYBOOK, selection.assigned_vm_ids),)
    if 'resource_metrics' in selection.config:
        controllers = tuple(vm.vm_id for vm in resources if vm.tags.get('role') == 'controller')
        actions += (PlaybookAction(metrics.PLAYBOOK, controllers),)
    return actions


def _plan_images(selection, owner, resources, actions):
    images = kubernetes.DESCRIPTOR.plan_images(selection, owner, resources, actions)
    if selection.config["runtime"] != "runc":
        workers = tuple(vm.vm_id for vm in resources if vm.tags.get("role") == "worker")
        images += (ImageDeclaration(owner, "jaeger", JAEGER_SOURCE, "jaeger:1.47", workers,
                                    "linux/amd64", JAEGER_CONFIG),)
    if 'resource_metrics' in selection.config:
        nodes = tuple(vm.vm_id for vm in resources)
        pin = selection.config['image_pins']['metrics-server']
        images += (ImageDeclaration(owner, 'metrics-server', pin['source_ref'],
                                    'metrics-server:v0.7.2', nodes, 'linux/amd64',
                                    pin['config_digest']),)
    return images


DESCRIPTOR = ModuleDescriptor(
    ModuleKind.SOFTWARE, "kube_kata", software_role="orchestrator",
    provides=("orchestrator.kubernetes", "orchestrator.kube_kata", "capability.observability_host"),
    resolve_options=_resolve_options, placement_tags=_placement_tags,
    plan_actions=_plan_actions, plan_images=_plan_images,
)
