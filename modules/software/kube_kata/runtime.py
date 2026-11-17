"""Owned runc/Kata-QEMU software preparation, without workload qualification."""

from collections.abc import Mapping
import copy
from dataclasses import replace
import json
import re
import tomllib

from infrastructure.orchestration_schema import guest_login_name
from input.configuration.image_requirements import verified_image_ref
from modules.runtime_dispatch import PreparedSoftware, SoftwareRuntime
from modules.software.kube_kata import artifact, descriptor, metrics
from modules.software.kubecontrol import runtime as kubecontrol
from modules.software.kubernetes.runtime_assets import (
    check_containerd_config, prepare_kubernetes_assets,
)
from modules.software.phase_execution import retained_query


def _require(value, message):
    if not value:
        raise ValueError(message)


def preflight(experiment, plan, selection, actions):
    """Validate the complete exact owner's actions and image obligations, without effects."""
    options = dict(selection.config)
    if isinstance(options.get("image_pins"), Mapping):
        options["image_pins"] = {name: dict(pin) if isinstance(pin, Mapping) else pin
                                 for name, pin in options["image_pins"].items()}
    descriptor.DESCRIPTOR.resolve_options(options, "kube_kata", "options")
    resources = tuple(vm for vm in experiment.infrastructure.resources
                      if vm.vm_id in selection.assigned_vm_ids)
    roles = descriptor.DESCRIPTOR.placement_tags(resources, selection.config)
    _require(all(vm.tags.get("role") == roles[vm.vm_id]["role"] for vm in resources),
             "Kata placement differs from its exact controller/worker assignment")
    expected = descriptor.DESCRIPTOR.plan_actions(selection, resources)
    _require(tuple(entry.action for entry in actions) == expected,
             "Kata requires its complete exact owned action sequence")
    phase, = (phase for phase in plan.phases if phase.phase == "software")
    owner = "software.module:" + selection.id
    actual = tuple(image for image in phase.images if image.owner == owner)
    images = descriptor.DESCRIPTOR.plan_images(selection, owner, resources, expected)
    _require(sorted(actual, key=lambda image: image.role)
             == sorted(images, key=lambda image: image.role),
             "Kata image obligations differ from the exact owned cohort")


def base_recipe(selection, registry_authority):
    """Admit the Kata archive before base effects; install it only in software."""
    if selection.config["runtime"] == "kata-qemu":
        artifact.verify_archive(selection.config["kata_artifact"])
    return kubecontrol.base_recipe(selection, registry_authority)


def _kubernetes_context(context):
    # The same owner, selection, targets and staged transport survive this finite projection.
    return replace(context, actions=context.actions[:2],
                   images=tuple(image for image in context.images
                                if image.role not in ("jaeger", "metrics-server")))


def _jaeger_reference(context, assets):
    owner = "software.module:" + context.selection.id
    workers = tuple(guest.vm_id for resource, guest in context.targets
                    if resource.tags.get("role") == "worker")
    declarations = tuple(image for image in context.images
                         if image.owner == owner and image.role == "jaeger")
    _require(len(declarations) == 1, "Kata requires exactly one owned Jaeger declaration")
    declaration = declarations[0]
    _require(declaration.source_ref == descriptor.JAEGER_SOURCE
             and declaration.expected_config_digest == descriptor.JAEGER_CONFIG
             and declaration.target_vm_ids == workers
             and declaration.local_name == "jaeger:1.47" and declaration.platform == "linux/amd64",
             "Jaeger declaration differs from the selected worker inputs")
    staged = tuple(image for image in context.staged_images
                   if image.local_name == declaration.local_name)
    _require(len(staged) == 1, "Missing or duplicated staged Jaeger input")
    image = staged[0]
    _require((owner, "jaeger") in image.bindings
             and image.identity.platform == "linux/amd64"
             and image.identity.manifest_digest == declaration.source_manifest_digest
             and image.identity.config_digest == descriptor.JAEGER_CONFIG,
             "Staged Jaeger identity differs")
    return verified_image_ref(context.images, {image.local_name: image.immutable_ref},
                              assets.authority, owner, "jaeger")


def _query(context, guest, arguments, *, timeout=30):
    policy = kubecontrol.accept_kubectl_trace_stderr if arguments[0] == "/usr/bin/kubectl" else None
    return retained_query(context, guest, arguments, timeout=timeout, stderr_policy=policy)


def _docker_package_readback(context):
    """Retain exact worker package provenance before the delegated CRI configuration check."""
    expected = sorted(('docker-ce=5:26.1.3-1~ubuntu.22.04~jammy',
                       'docker-ce-cli=5:26.1.3-1~ubuntu.22.04~jammy', 'containerd.io=1.7.27-1'))
    for resource, guest in context.targets:
        if resource.tags.get('role') == 'worker':
            observed = _query(context, guest, ['/usr/bin/dpkg-query', '--show',
                '--showformat=${Package}=${Version}\\n', 'containerd.io', 'docker-ce',
                'docker-ce-cli'])
            _require(sorted(observed) == expected,
                     'Installed canonical Docker/containerd package versions differ')


def _postcheck(context, inventory, reference, assets):
    controller, = (guest for resource, guest in context.targets
                   if resource.tags.get("role") == "controller")
    document = json.loads("\n".join(_query(context, controller, [
        "/usr/bin/kubectl", "--request-timeout=10s", "get", "runtimeclass",
        "kata-qemu", "kata-fc", "runc", "-o", "json",
    ])))
    _require({row["metadata"]["name"]: row["handler"] for row in document["items"]}
             == {name: name for name in ("kata-qemu", "kata-fc", "runc")}
             and len(document["items"]) == 3, "Kata RuntimeClass handlers differ")
    workers = inventory["all"]["children"]["clouds"]["children"]
    for resource, guest in context.targets:
        if resource.tags.get("role") != "worker":
            continue
        variables = workers[f"kata_worker_{guest.vm_id}"]["vars"]
        _query(context, guest, ["sudo", "-n", "/bin/sh", "-c",
            "test -c /dev/kvm && test -r /dev/kvm && test -w /dev/kvm && "
            "test -x /opt/kata/bin/containerd-shim-kata-v2 && "
            "test -x /usr/local/bin/containerd-shim-kata-qemu-v2 && "
            "test -x /usr/local/bin/containerd-shim-kata-fc-v2"])
        version = _query(context, guest, ["/opt/kata/bin/kata-runtime", "--version"])
        _require(any(re.fullmatch(r"kata-runtime\s*:\s*3\.1\.3\s*", line) for line in version),
                 "Installed Kata runtime version differs")
        for hypervisor in ("qemu", "fc"):
            wrapper = _query(context, guest, ["cat", "/usr/local/bin/containerd-shim-kata-"
                                              + hypervisor + "-v2"])
            _require("\n".join(wrapper) + "\n" == (
                "#!/bin/bash\nKATA_CONF_FILE=/opt/kata/share/defaults/kata-containers/"
                f"configuration-{hypervisor}.toml /opt/kata/bin/containerd-shim-kata-v2 \"$@\"\n"
            ), "Installed Kata shim wrapper differs")
            config = tomllib.loads("\n".join(_query(context, guest, ["sudo", "-n", "cat",
                f"/opt/kata/share/defaults/kata-containers/configuration-{hypervisor}.toml"])))
            _require(config["runtime"]["enable_tracing"] is True, "Kata tracing is disabled")
        config = tomllib.loads("\n".join(_query(context, guest, [
            "sudo", "-n", "cat", "/etc/containerd/config.toml"])))
        cri = config["plugins"]["io.containerd.grpc.v1.cri"]["containerd"]
        _require(cri["snapshotter"] == "overlayfs" and cri["default_runtime_name"] == "runc"
                 and all(cri["runtimes"]["kata-" + name]["runtime_type"]
                         == f"io.containerd.kata-{name}.v2" for name in ("qemu", "fc")),
                 "Kata containerd runtime or snapshotter differs")
        live = json.loads("\n".join(_query(context, guest, ["sudo", "-n", "crictl", "info"])))
        check_containerd_config(live, assets.authority, assets.image("pause").immutable_ref)
        active = live["config"]["containerd"]
        _require(active["snapshotter"] == "overlayfs" and active["defaultRuntimeName"] == "runc"
                 and all(active["runtimes"]["kata-" + name]["runtimeType"]
                         == f"io.containerd.kata-{name}.v2" for name in ("qemu", "fc")),
                 "Active Kata CRI handler or snapshotter differs")
        name = variables["rm_kata_containers_jaeger_container_name"]
        containers = json.loads("\n".join(_query(context, guest,
                                               ["sudo", "-n", "docker", "inspect", name])))
        _require(len(containers) == 1, "Expected one owned Jaeger container")
        container = containers[0]
        _require(container["State"]["Running"] is True
                 and container["Image"] == descriptor.JAEGER_CONFIG
                 and container["Config"]["Image"] == reference
                 and container["Config"]["Labels"].get("io.continuum.owner")
                 == "software.module:" + context.selection.id
                 and container["Config"]["Labels"].get("io.continuum.guest_uuid") == guest.uuid,
                 "Jaeger running container ownership/image differs")
        images = json.loads("\n".join(_query(context, guest,
            ["sudo", "-n", "docker", "image", "inspect", reference])))
        _require(len(images) == 1 and images[0]["Id"] == descriptor.JAEGER_CONFIG
                 and reference in images[0]["RepoDigests"], "Jaeger image readback differs")
        services = json.loads("\n".join(_query(context, guest, [
            "curl", "--fail", "--silent", "--show-error", "--max-time", "10",
            "http://127.0.0.1:16686/api/services"])))
        _require(isinstance(services.get("data"), list), "Jaeger query API is not ready")


def prepare(context):
    """Prepare exact Kubernetes actions and the explicit owned Kata software action."""
    archive = None
    if context.selection.config["runtime"] == "kata-qemu":
        archive = artifact.verify_archive(context.selection.config["kata_artifact"])
    resource_metrics = metrics.bind(context) if 'resource_metrics' in context.selection.config \
        else None
    kubernetes_context = _kubernetes_context(context)
    assets = prepare_kubernetes_assets(
        context.selection, context.targets, kubernetes_context.images, context.staged_images,
        context.forwards, context.flannel_source,
    )
    reference = _jaeger_reference(context, assets) if archive is not None else None
    prepared = kubecontrol.prepare(kubernetes_context)
    if archive is None and resource_metrics is None:
        return prepared
    inventories = list(prepared.inventories)
    inventory = copy.deepcopy(prepared.inventories[-1])
    if archive is not None:
        _kata_inventory(context, archive, reference, assets, inventory)
        inventories.append(inventory)
    metrics_index = len(inventories)
    if resource_metrics is not None:
        controller_group = copy.deepcopy(inventory['all']['children']['cloudcontroller'])
        inventories.append({'all': {'children': {'cloudcontroller': controller_group},
                                    'vars': {'rm_kata_metrics_manifest': resource_metrics[1]}}})

    def after_action(index):
        if index in (0, 1):
            prepared.after_action(index)
        elif resource_metrics is not None and index == metrics_index:
            context.forwards.assert_live()
            controller, = (guest for resource, guest in context.targets
                           if resource.tags.get('role') == 'controller')
            metrics.verify(lambda guest, arguments, timeout: _query(
                context, guest, arguments, timeout=timeout), controller,
                tuple(guest for _resource, guest in context.targets), resource_metrics[0],
                context.selection.config['resource_metrics'])
        elif archive is not None and index == 2:
            context.forwards.assert_live()
            _docker_package_readback(context)
            prepared.after_action(1)  # Readiness/images are rechecked after containerd restart.
            _postcheck(context, inventory, reference, assets)
        else:
            raise ValueError("Kata action index is outside the owned sequence")

    return PreparedSoftware(tuple(inventories), after_action)


def _kata_inventory(context, archive, reference, assets, inventory):
    """Add worker-local Kata values without widening the admitted SSH host fields."""
    inventory["all"]["vars"].update({
        "rm_kata_containers_canonical": True,
        "rm_kata_containers_archive": str(archive),
        "rm_kata_containers_archive_sha256": artifact.RELEASE_SHA256,
        "rm_kata_containers_jaeger_image_ref": reference,
        "rm_kata_containers_registry_ip": assets.authority,
        "rm_kata_containers_use_overlayfs": True,
        "rm_kata_containers_owner": "software.module:" + context.selection.id,
    })
    workers = inventory["all"]["children"]["clouds"]
    hosts = workers.pop("hosts")
    workers["children"] = {}
    for resource, guest in context.targets:
        if resource.tags.get("role") == "worker":
            alias = f"vm_{guest.vm_id}"
            workers["children"][f"kata_worker_{guest.vm_id}"] = {
                "hosts": {alias: hosts[alias]},
                "vars": {
                    "rm_kata_containers_username": guest_login_name(guest.name),
                    "rm_kata_containers_guest_uuid": guest.uuid,
                    "rm_kata_containers_jaeger_container_name": "continuum-kata-" + guest.uuid,
                },
            }

RUNTIME = SoftwareRuntime("kube_kata", preflight, base_recipe, prepare)
