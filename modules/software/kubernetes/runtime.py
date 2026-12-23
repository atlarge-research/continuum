"""Own stock Kubernetes software admission, inventories and authenticated readiness."""

from ipaddress import IPv4Address, IPv4Interface, IPv4Network
import json
from pathlib import Path
import re
import time
from uuid import uuid4

import yaml

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from infrastructure.qemu.qemu import BaseRecipe
from modules.runtime_dispatch import PreparedSoftware, SoftwareRuntime
from modules.software.kubernetes.runtime_assets import (
    check_containerd_config, check_cri_image, check_kubeadm_aliases, check_pause_container,
    check_modern_containerd_files, check_modern_containerd_info, check_modern_cri_version,
    check_system_pods, prepare_kubernetes_assets, ready_sandbox_ids,
    retained_kubernetes_assets,
)
from modules.software.phase_execution import retained_query
from modules.software.kubernetes import cri_profile

_KUBE_PLAYBOOK = "playbooks/resource_manager/k8s_cluster.yml"
_KUBE_REGISTRY = "playbooks/resource_manager/k8s_registry.yml"
_MODERN_KUBE_REGISTRY = "modules/software/kubernetes/modern_registry.yml"
_NODE_QUERY = ("kubectl", "--request-timeout=10s", "get", "nodes", "-o", "json")
STOCK_K8S_PACKAGE_VERSION = "1.27.0-2.1"
STOCK_CONTAINERD_PACKAGE_VERSION = "1.7.27-1"
_POD_SUBNET = "10.244.0.0/16"


def preflight(experiment, plan, selection, actions):
    """Validate only the exact owner's compiled actions, role placement and image obligations."""
    version = selection.config.get("kube_version")
    if version not in ("v1.27.0", "v1.35.0"):
        raise ValueError("stock Kubernetes requires qualified v1.27.0 or explicit v1.35.0 pins")
    if version == "v1.35.0" and experiment.provider.config.get("guest_release") != "22.04":
        raise ValueError("modern stock Kubernetes requires explicit guest_release 22.04")
    registry = _MODERN_KUBE_REGISTRY if version == "v1.35.0" else _KUBE_REGISTRY
    expected = (registry, _KUBE_PLAYBOOK)
    manifest = selection.config.get("flannel_manifest_sha256")
    if not manifest:
        raise ValueError("scoped Kubernetes requires verified stock and Flannel inputs")
    resources = tuple(vm for vm in experiment.infrastructure.resources
                      if vm.vm_id in selection.assigned_vm_ids)
    controllers = [vm for vm in resources if vm.tags.get("role") == "controller"]
    if not resources or any(vm.tier != "cloud" for vm in resources):
        raise ValueError("stock Kubernetes requires cloud guest assignments")
    if len(controllers) != 1:
        raise ValueError("Kubernetes requires exactly one assigned controller")
    if len(actions) != len(expected):
        raise ValueError("scoped software plan must include every selected module action")
    for entry, playbook in zip(actions, expected):
        extra = {"flannel_manifest_sha256": manifest} if playbook == registry else {}
        if (entry.action.playbook != playbook or entry.action.vm_ids != selection.assigned_vm_ids
            or entry.action.extra_vars != extra):
            raise ValueError(f"{selection.id}: action must target its exact assigned guests")
    phase, = (phase for phase in plan.phases if phase.phase == "software")
    owner = f"software.module:{selection.id}"
    actual = tuple(image for image in phase.images if image.owner == owner)
    expected_images = selection.descriptor.plan_images(selection, owner, resources, actions)
    if sorted(actual, key=lambda image: image.role) != sorted(
        expected_images, key=lambda image: image.role,
    ) or len(actual) != 9:
        raise ValueError("Kubernetes requires every planned stock and Flannel image")
    if "cri_profile" in selection.config:
        cri_profile.admit(selection.config["cri_profile"])


def base_recipe(selection, registry_authority):
    """Return the existing qualified QEMU stock base recipe for this software owner."""
    if (selection.config["kube_version"] not in ("v1.27.0", "v1.35.0")
        or not isinstance(registry_authority, str)
        or re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", registry_authority) is None
        or not 1 <= int(registry_authority.rpartition(":")[2]) <= 65535):
        raise ValueError(
            "stock Kubernetes base recipe requires its pinned version and loopback registry"
        )
    variables = {
        "registry_ip": registry_authority,
        "continuum_k8s_package_version": STOCK_K8S_PACKAGE_VERSION,
        "continuum_containerd_package_version": STOCK_CONTAINERD_PACKAGE_VERSION,
        "continuum_install_binary_override": False,
        "continuum_kubeversion": "1.27.0", "continuum_kubeversion_major": "v1.27",
        "continuum_kubeversionstrp": "v1270",
        "kubeversion": "1.27.0", "kubeversion_major": "v1.27", "kubeversionstrp": "v1270",
    }
    if selection.config["kube_version"] == "v1.35.0":
        variables.update({
            "continuum_k8s_package_version": "1.35.0-1.1",
            "continuum_containerd_package_version": "2.3.6-1~ubuntu.22.04~jammy",
            "rm_k8s_repo_major": "v1.35",
            "rm_mosquitto_version": "2.0.11-1ubuntu1.2",
            "rm_modern_containerd_registry_authority": registry_authority,
            "rm_modern_containerd_pause_image": (
                registry_authority + "/pause@"
                + selection.config["image_pins"]["pause"]["source_ref"].partition("@")[2]
            ),
            "continuum_kubeversion": "1.35.0", "continuum_kubeversion_major": "v1.35",
            "continuum_kubeversionstrp": "v1350",
            "kubeversion": "1.35.0", "kubeversion_major": "v1.35", "kubeversionstrp": "v1350",
        })
    if "cri_profile" in selection.config:
        option = cri_profile.resolve_option(selection.config["cri_profile"])
        variables["continuum_cri_profile_fingerprint"] = option["sha256"]
    return BaseRecipe((
        ("modules/software/kubernetes/modern_base.yml"
         if selection.config["kube_version"] == "v1.35.0"
         else "playbooks/resource_manager/k8s_base_install.yml"),
        "playbooks/infrastructure/common_base_install.yml",
    ), variables)


def _inventory(context, assets, join_file):
    names, groups = {}, {}
    controller = None
    for resource, guest in context.targets:
        hostname = guest.name.replace("_", "")
        if (not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", hostname)
            or hostname in names or str(IPv4Address(guest.ip)) != guest.ip):
            raise ValueError(f"invalid or duplicate guest hostname/address for VM {guest.vm_id}")
        names[hostname] = guest.ip
        if resource.tier != "cloud":
            raise ValueError("stock Kubernetes requires cloud guest assignments")
        group = "clouds"
        if resource.tags.get("role") == "controller":
            if controller is not None:
                raise ValueError("Kubernetes requires exactly one assigned controller")
            controller, group = guest, "cloudcontroller"
        host = {
            "ansible_host": guest.ip, "ansible_user": guest_login_name(guest.name),
            "ansible_ssh_private_key_file": str(context.ssh_key),
        }
        groups.setdefault(group, {"hosts": {}})["hosts"][f"vm_{guest.vm_id}"] = host
    if controller is None:
        raise ValueError("Kubernetes requires exactly one assigned controller")
    variables = {
        "rm_k8s_control_plane_cloud_ip": controller.ip,
        "rm_k8s_control_plane_username": guest_login_name(controller.name),
        "rm_k8s_control_plane_kubeversion":
            context.selection.config["kube_version"].removeprefix("v"),
        "continuum_scoped_join_dir": str(context.scratch),
        "continuum_scoped_join_file": join_file,
        "continuum_scoped_join_workers": len(context.targets) > 1,
        "continuum_scoped_kubernetes": True,
        "rm_k8s_control_plane_image_repository": assets.software_repository or assets.authority,
        "rm_containerd_setup_registry_ip": assets.authority,
        "rm_containerd_setup_pause_image": assets.image("pause").immutable_ref,
        "rm_containerd_setup_config_src": str(
            Path(__file__).resolve().parents[3] / "resource_manager/kubernetes/cloud/config.toml"
        ),
        "continuum_scoped_flannel_manifest": assets.flannel_manifest,
        "continuum_scoped_flannel_path": join_file.removesuffix(".sh") + "-flannel.yml",
    }
    if context.selection.config["kube_version"] == "v1.35.0":
        variables.update({
            "rm_modern_containerd_registry_authority": assets.authority,
            "rm_modern_containerd_pause_image": assets.image("pause").immutable_ref,
        })
    capacity = context.selection.config.get("pod_capacity")
    if capacity is not None:
        init_path = join_file.removesuffix(".sh") + "-init.yml"
        variables["continuum_scoped_kubeadm_init_path"] = init_path
        variables["continuum_scoped_kubeadm_init"] = yaml.safe_dump_all((
            {"apiVersion": "kubeadm.k8s.io/v1beta3", "kind": "InitConfiguration",
             "localAPIEndpoint": {"advertiseAddress": controller.ip},
             "nodeRegistration": {"name": controller.name.replace("_", "")}},
            {"apiVersion": "kubeadm.k8s.io/v1beta3", "kind": "ClusterConfiguration",
             "apiServer": {"certSANs": [controller.ip]},
             "imageRepository": assets.software_repository or assets.authority,
             "kubernetesVersion": context.selection.config["kube_version"],
             "networking": {"podSubnet": _POD_SUBNET},
             "controllerManager": {"extraArgs": {
                 "node-cidr-mask-size": str(capacity["node_cidr_prefix"])}}},
            {"apiVersion": "kubelet.config.k8s.io/v1beta1", "kind": "KubeletConfiguration",
             "maxPods": capacity["max_pods"]},
        ), sort_keys=False)
    return {"all": {"children": groups, "vars": variables}}, controller, names


def _guest_command(guest, ssh_key, known_hosts, arguments):
    return [
        "ssh", *scoped_ssh_options(known_hosts), "-i", str(ssh_key), "--",
        f"{guest_login_name(guest.name)}@{guest.ip}", *arguments,
    ]


def _kubeadm_image_warning(arguments, errors, assets):
    if assets is None or tuple(arguments) != (
        "kubeadm", "config", "images", "list", "--kubernetes-version", "v1.27.0",
        "--image-repository", assets.software_repository or assets.authority,
    ) or len(errors) != 1:
        return False
    etcd_version = assets.image("etcd").alias.rpartition(":")[2]
    message = (
        "could not find officially supported version of etcd for Kubernetes v1.27.0, "
        f"falling back to the nearest etcd version ({etcd_version})"
    )
    return re.fullmatch(
        r"W[0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6} +[0-9]+ images\.go:80\] "
        + re.escape(message), errors[0],
    ) is not None


def _query(runner, guest, ssh_key, known_hosts, arguments, *, timeout=30, assets=None):
    command = _guest_command(guest, ssh_key, known_hosts, arguments)
    output, errors = runner.run_command(command, check=False, timeout_seconds=timeout)
    if errors:
        if not _kubeadm_image_warning(arguments, errors, assets):
            guest_command = " ".join(arguments[:4])[:160]
            stderr = "\n".join(errors[-20:])[-4096:]
            raise ValueError(
                f"VM {guest.vm_id}: verified Kubernetes command failed: {guest_command}"
                f"\nstderr:\n{stderr}"
            )
        check_kubeadm_aliases(output, assets.kubeadm_aliases)
    return output


def _preflight_kubeadm(query, controller, version, assets, *, expected_binary_version=None):
    query(controller, ("sudo", "-n", "test", "!", "-e", "/etc/kubernetes/admin.conf"))
    expected = version if expected_binary_version is None else expected_binary_version
    if query(controller, ("kubeadm", "version", "-o", "short")) != [expected]:
        raise ValueError("installed kubeadm version does not match the resolved Kubernetes version")
    aliases = query(controller, (
        "kubeadm", "config", "images", "list",
        "--kubernetes-version", version, "--image-repository",
        assets.software_repository or assets.authority,
    ))
    check_kubeadm_aliases(aliases, assets.kubeadm_aliases)


def _json(query, guest, arguments):
    return json.loads("\n".join(query(guest, arguments)))


def check_scoped_nodes(payload, expected):
    """Require exactly the assigned Kubernetes names, InternalIPs, and Ready conditions."""
    if not expected:
        raise ValueError("expected Kubernetes node set is empty")
    try:
        rows = payload["items"]
        if not isinstance(rows, list):
            raise ValueError("Kubernetes node list has an invalid items field")
        seen = set()
        for row in rows:
            name = row["metadata"]["name"]
            if not isinstance(name, str) or name not in expected or name in seen:
                raise ValueError(f"unexpected or duplicate Kubernetes node {name!r}")
            seen.add(name)
            status = row["status"]
            addresses = [
                address["address"]
                for address in status["addresses"] if address["type"] == "InternalIP"
            ]
            ready = [
                condition["status"]
                for condition in status["conditions"] if condition["type"] == "Ready"
            ]
            if addresses != [expected[name]] or ready != ["True"]:
                raise ValueError(f"Kubernetes node {name!r} has unexpected InternalIP or readiness")
        if seen != set(expected):
            raise ValueError(f"Kubernetes nodes missing: {sorted(set(expected) - seen)}")
    except (KeyError, TypeError) as exc:
        raise ValueError("Kubernetes node list has invalid identity or status fields") from exc


def ready_nodes(query, controller, names, *, attempts=1, retry_timeouts=False):
    """Return the exact Ready node list on which subsequent version checks must operate."""
    retryable = (ValueError, TimeoutError) if retry_timeouts else (ValueError,)
    failure = None
    for attempt in range(attempts):
        try:
            nodes = _json(query, controller, _NODE_QUERY)
            check_scoped_nodes(nodes, names)
            return nodes
        except retryable as exc:
            failure = exc
        if attempt + 1 < attempts:
            time.sleep(5)
    raise ValueError(f"assigned Kubernetes nodes did not become Ready: {failure}") from failure


def _pod_networks(nodes, names, capacity):
    """Check all assigned CIDRs and distinguish missing Flannel reports from invalid ones."""
    check_scoped_nodes(nodes, names)
    pending = []
    cluster = IPv4Network(_POD_SUBNET)
    networks = {}
    for node in nodes["items"]:
        name = node["metadata"]["name"]
        cidr = node["spec"]["podCIDR"]
        network = IPv4Network(cidr)
        if (node["status"]["allocatable"]["pods"] != str(capacity["max_pods"])
                or node["spec"]["podCIDRs"] != [cidr]
                or network.prefixlen != capacity["node_cidr_prefix"]
                or not network.subnet_of(cluster) or network in networks.values()):
            raise ValueError(f"assigned Kubernetes node {name} has unexpected pod capacity or CIDR")
        networks[name] = network
        signals = [
            (condition.get("status"), condition.get("reason"))
            for condition in node["status"]["conditions"]
            if condition["type"] == "NetworkUnavailable"
        ]
        if not signals:
            pending.append(name)
        elif signals != [("False", "FlannelIsUp")]:
            raise ValueError(f"assigned Kubernetes node {name} has unexpected Flannel status")
    return networks, pending


def _check_pod_capacity(query, controller, names, targets, capacity):
    """Wait for Flannel on Ready nodes, then verify every guest's native subnet."""
    previous = None
    for attempt in range(5):
        nodes = _json(query, controller, _NODE_QUERY)
        networks, pending = _pod_networks(nodes, names, capacity)
        if previous is not None and networks != previous:
            raise ValueError("assigned Kubernetes PodCIDRs changed while waiting for Flannel")
        if not pending:
            break
        if attempt == 4:
            raise ValueError(f"Flannel status missing on assigned nodes: {', '.join(pending)}")
        previous = networks
        time.sleep(5)

    for _resource, guest in targets:
        output = query(guest, ("sudo", "-n", "cat", "/run/flannel/subnet.env"))
        subnets = [line.partition("=")[2] for line in output if line.startswith("FLANNEL_SUBNET=")]
        clusters = [line for line in output if line.startswith("FLANNEL_NETWORK=")]
        network = networks[guest.name.replace("_", "")]
        if (len(subnets) != 1 or IPv4Interface(subnets[0]).network != network
                or clusters != [f"FLANNEL_NETWORK={_POD_SUBNET}"]):
            raise ValueError(f"VM {guest.vm_id} Flannel subnet differs from its assigned PodCIDR")


def _check_guest_images(query, targets, assets, *, pull=False, modern=False):
    pause = assets.image("pause").immutable_ref
    for _resource, guest in targets:
        config = _json(query, guest, ("sudo", "-n", "crictl", "info"))
        if modern:
            check_modern_containerd_info(config, network_ready=not pull)
            check_modern_cri_version(query(guest, ("sudo", "-n", "crictl", "version")))
            source, dump, hosts = (
                "\n".join(query(guest, arguments)) for arguments in (
                    ("sudo", "-n", "cat", "/etc/containerd/config.toml"),
                    ("sudo", "-n", "containerd", "config", "dump"),
                    ("sudo", "-n", "cat", "/etc/containerd/continuum-certs.d/"
                     + assets.authority + "/hosts.toml"),
                )
            )
            check_modern_containerd_files(source, dump, hosts, assets.authority, pause)
        else:
            check_containerd_config(config, assets.authority, pause)
        for image in assets.images:
            if guest.vm_id not in image.vm_ids:
                continue
            ref = (
                image.immutable_ref if image.role in {"pause", "flannel", "flannel-cni-plugin"}
                else image.alias
            )
            if pull:
                query(guest, ("sudo", "-n", "crictl", "pull", ref), timeout=120)
            actual = _json(query, guest, ("sudo", "-n", "crictl", "inspecti", "-o", "json", ref))
            check_cri_image(actual, image.immutable_ref, image.config_digest)


def _check_installed_pods(query, controller, names, targets, assets, *, attempts=5):
    """Validate only provider-owned namespaces; other software verifies its own workloads."""
    controller_name = controller.name.replace("_", "")
    pause = assets.image("pause")
    for attempt in range(attempts):
        try:
            pods = {"items": []}
            for namespace in ("kube-system", "kube-flannel"):
                pods["items"].extend(_json(query, controller, (
                    "kubectl", "--request-timeout=10s", "get", "pods", "-n", namespace,
                    "-o", "json",
                ))["items"])
            sandboxes = check_system_pods(pods, names, controller_name, assets)
            for _resource, guest in targets:
                listing = {"items": []}
                for namespace in ("kube-system", "kube-flannel"):
                    listing["items"].extend(_json(query, guest, (
                        "sudo", "-n", "crictl", "pods", "--namespace", "^" + namespace + "$",
                        "-o", "json",
                    ))["items"])
                expected = sandboxes[guest.name.replace("_", "")]
                for sandbox in ready_sandbox_ids(listing, expected):
                    actual = _json(query, guest, (
                        "sudo", "-n", "crictl", "inspectp", "-o", "json", sandbox,
                    ))
                    reference = check_pause_container(
                        actual, sandbox, pause.immutable_ref, pause.alias,
                    )
                    image = _json(query, guest, (
                        "sudo", "-n", "crictl", "inspecti", "-o", "json", reference,
                    ))
                    check_cri_image(image, pause.immutable_ref, pause.config_digest)
            return
        except ValueError:
            if attempt + 1 == attempts:
                raise
            time.sleep(5)


def prepare(context, *, expected_binary_version=None, kubectl_stderr_policy=None):
    """Bind staged identities and finish authenticated read-only kubeadm checks."""
    assets = prepare_kubernetes_assets(
        context.selection, context.targets, context.images, context.staged_images,
        context.forwards, context.flannel_source,
    )
    join_file = f"/run/continuum-kubeadm-{uuid4().hex}.sh"
    inventory, controller, names = _inventory(context, assets, join_file)
    modern = context.selection.config["kube_version"] == "v1.35.0"

    def query(guest, arguments, *, timeout=30):
        if not any(guest == assigned for _resource, assigned in context.targets):
            raise ValueError("Kubernetes command is outside its admitted guest scope")
        if modern or tuple(arguments) == ("sudo", "-n", "crictl", "info"):
            return retained_query(context, guest, arguments, timeout=timeout)
        if kubectl_stderr_policy is not None and arguments[0] == 'kubectl':
            return retained_query(context, guest, arguments, timeout=timeout,
                                  stderr_policy=kubectl_stderr_policy)
        return _query(
            context.runner, guest, context.ssh_key, context.known_hosts, arguments, timeout=timeout,
            assets=assets,
        )

    _preflight_kubeadm(query, controller, context.selection.config["kube_version"], assets,
                       expected_binary_version=expected_binary_version)
    if "cri_profile" in context.selection.config:
        cri_profile.prepare_inventory(context, inventory, assets, query)

    def after_action(index):
        context.forwards.assert_live()
        if context.actions[index].action.playbook in (_KUBE_REGISTRY, _MODERN_KUBE_REGISTRY):
            if "cri_profile" in context.selection.config:
                cri_profile.verify_activation(context, query)
            _check_guest_images(query, context.targets, assets, pull=True, modern=modern)
        else:
            ready_nodes(query, controller, names, attempts=5, retry_timeouts=modern)
            _check_guest_images(query, context.targets, assets, modern=modern)
            _check_installed_pods(query, controller, names, context.targets, assets)
            if "pod_capacity" in context.selection.config:
                _check_pod_capacity(query, controller, names, context.targets,
                                    context.selection.config["pod_capacity"])

    return PreparedSoftware(tuple(inventory for _action in context.actions), after_action)


def verify_retained(context, prior_evidence):
    """Check existing stock services/images without fresh kubeadm or image pulls."""
    assets = retained_kubernetes_assets(
        context.selection, context.targets, context.images, prior_evidence.images,
        prior_evidence.registry_authority, context.flannel_source,
        namespace=prior_evidence.registry_namespace,
    )
    _inventory_unused, controller, names = _inventory(context, assets, "")
    kubeconfig = f"/home/{guest_login_name(controller.name)}/.kube/config"
    endpoint = "unix:///run/containerd/containerd.sock"
    deadline = time.monotonic() + 180

    def query(guest, arguments, *, timeout=30):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("retained Kubernetes verification deadline exhausted")
        if arguments[0] == "kubectl":
            arguments = ("kubectl", f"--kubeconfig={kubeconfig}", *arguments[1:])
        elif arguments[:3] == ("sudo", "-n", "crictl"):
            arguments = (*arguments[:3], f"--runtime-endpoint={endpoint}",
                         f"--image-endpoint={endpoint}", *arguments[3:])
        return retained_query(context, guest, arguments, timeout=min(timeout, remaining))

    if "cri_profile" in context.selection.config:
        cri_profile.verify_existing(context, query, assets, prior_evidence)

    server = query(controller, ("kubectl", "config", "view", "--minify", "-o",
                                "jsonpath={.clusters[0].cluster.server}"))
    if server != [f"https://{controller.ip}:6443"]:
        raise ValueError("retained Kubernetes configuration targets a different controller")
    version = _json(query, controller,
                    ("kubectl", "--request-timeout=10s", "version", "-o", "json"))
    expected = context.selection.config["kube_version"]
    if any(version[key]["gitVersion"] != expected for key in ("clientVersion", "serverVersion")):
        raise ValueError("retained Kubernetes configured version differs")
    nodes = ready_nodes(query, controller, names)
    if any(row["status"]["nodeInfo"]["kubeletVersion"] != expected for row in nodes["items"]):
        raise ValueError("retained Kubernetes kubelet version differs")
    _check_guest_images(query, context.targets, assets,
                        modern=context.selection.config["kube_version"] == "v1.35.0")
    _check_installed_pods(query, controller, names, context.targets, assets, attempts=1)


RUNTIME = SoftwareRuntime("kubernetes", preflight, base_recipe, prepare, verify_retained)
