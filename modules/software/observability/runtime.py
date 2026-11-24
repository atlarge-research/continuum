"""Own the finite whole-cluster monitoring recipe and controller-only verification."""

from collections import Counter
from ipaddress import IPv4Address
import hashlib
import json
from pathlib import Path
import time
from uuid import UUID, uuid4

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from infrastructure.pinned_image_registry import OwnedRegistry, SharedRegistry, StagedImage
from infrastructure.qemu.qemu import BaseRecipe
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import verified_image_ref
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from modules.runtime_dispatch import PreparedSoftware, SoftwareRuntime
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.software.observability import runtime_assets as assets

_PLAYBOOK = "playbooks/resource_manager/k8s_observability.yml"
_CAPABILITY = "capability.observability_host"
_READY_SECONDS = 300
_REPLICAS = {
    "grafana": 1,
    "blackbox-exporter": 1,
    "kube-state-metrics": 1,
    "prometheus-operator": 1,
    "prometheus-adapter": 2,
    "k8s": 2,
    "main": 3,
}


class ReadinessPending(ValueError):
    """Expected, correctly owned monitoring resources have not become ready yet."""


def preflight(experiment, plan, selection, actions):
    """Admit the exact full bound provider without depending on a module brand."""
    owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
    bindings = tuple(
        binding
        for binding in experiment.capability_bindings
        if binding.consumer == owner and binding.capability == _CAPABILITY
    )
    providers = {
        ModuleIdentity(ModuleKind.SOFTWARE, module.id): module for module in experiment.software
    }
    if len(bindings) != 1 or len(bindings[0].providers) != 1:
        raise ValueError(
            f"{selection.id}: observability requires one bound host capability provider"
        )
    (identity,) = bindings[0].providers
    provider = providers.get(identity)
    if (
        not isinstance(identity, ModuleIdentity)
        or identity.kind != ModuleKind.SOFTWARE
        or provider is None
        or _CAPABILITY not in provider.descriptor.provides
        or selection.assigned_vm_ids != provider.assigned_vm_ids
    ):
        raise ValueError(
            f"{selection.id}: observability requires the whole bound provider assignment"
        )
    instances = sorted(
        {
            module.id
            for module in experiment.software
            if module.descriptor.name == selection.descriptor.name
            and any(
                binding.consumer == ModuleIdentity(ModuleKind.SOFTWARE, module.id)
                and binding.capability == _CAPABILITY
                and binding.providers == (identity,)
                for binding in experiment.capability_bindings
            )
        }
    )
    if len(instances) != 1:
        raise ValueError(
            f"software.modules[{','.join(instances)}]: duplicate whole-cluster observability "
            f"instances for software:{identity.id}"
        )
    resources = tuple(
        vm for vm in experiment.infrastructure.resources if vm.vm_id in selection.assigned_vm_ids
    )
    controllers = tuple(vm.vm_id for vm in resources if vm.tags.get("role") == "controller")
    if (
        selection.config
        or len(resources) != len(selection.assigned_vm_ids)
        or any(
            vm.tier != "cloud" or vm.tags.get("role") not in {"controller", "worker"}
            for vm in resources
        )
        or len(controllers) != 1
        or not any(vm.tags.get("role") == "worker" for vm in resources)
        or len(actions) != 1
        or actions[0].owner != owner
        or actions[0].owner_type != selection.descriptor.name
        or actions[0].action.playbook != _PLAYBOOK
        or actions[0].action.vm_ids != controllers
        or actions[0].action.extra_vars
    ):
        raise ValueError(
            f"{selection.id}: invalid controller-only observability action or topology"
        )
    (phase,) = (phase for phase in plan.phases if phase.phase == "software")
    actual = tuple(
        image for image in phase.images if image.owner == "software.module:" + selection.id
    )
    expected = assets.image_declarations(
        selection, "software.module:" + selection.id, resources, actions
    )
    if actual != expected:
        raise ValueError(
            f"{selection.id}: observability images differ from the fixed complete release"
        )


def base_recipe(_selection, _registry_authority):
    """Monitoring contributes no base packages; core adds its interpreter identity."""
    return BaseRecipe((), {})


def _bindings(context):
    if (
        len(context.targets) != 1
        or context.targets[0][0].tags.get("role") != "controller"
        or not isinstance(context.forwards, RegistryForwards)
    ):
        raise ValueError("observability requires its exact controller and typed registry forwards")
    registry = context.forwards.registry
    if (
        not isinstance(registry, (OwnedRegistry, SharedRegistry))
        or registry.guest_authority != registry.loopback
        or (isinstance(registry, OwnedRegistry) and registry.listener_nonce is None)
    ):
        raise ValueError("observability requires an owned forwarded loopback registry")
    if any(not isinstance(guest, GuestBinding) for guest in context.forwards.guests):
        raise ValueError("observability requires typed admitted forwarded guests")
    forwarded = {guest.vm_id: guest for guest in context.forwards.guests}
    ids = context.selection.assigned_vm_ids
    if (
        len(forwarded) != len(context.forwards.guests)
        or not set(ids) <= set(forwarded)
        or forwarded.get(context.targets[0][1].vm_id) != context.targets[0][1]
    ):
        raise ValueError("observability forwards do not cover the exact assigned guests")
    guests = tuple(forwarded[vm_id] for vm_id in ids)
    names = {guest.name.replace("_", ""): guest.ip for guest in guests}
    if len(names) != len(guests) or len(set(names.values())) != len(guests):
        raise ValueError("duplicate observability guest names or addresses")
    assets.node_affinity(tuple(names))
    for guest in guests:
        if str(IPv4Address(guest.ip)) != guest.ip:
            raise ValueError("invalid observability guest address")
    controller = context.targets[0][1]
    declarations = tuple(
        image
        for image in context.images
        if image.owner == "software.module:" + context.selection.id
    )
    expected = {
        role: (
            tuple(ids)
            if role in {"node-exporter", "kube-rbac-proxy"}
            else tuple(vm_id for vm_id in ids if vm_id != controller.vm_id)
        )
        for role in assets.IMAGE_PINS
    }
    if len(declarations) != 11 or {image.role for image in declarations} != set(expected):
        raise ValueError("observability requires all eleven planned image roles")
    staged = {
        image.local_name: image for image in context.staged_images if isinstance(image, StagedImage)
    }
    if len(staged) != len(context.staged_images):
        raise ValueError("invalid or duplicate staged monitoring images")
    verified = {name: image.immutable_ref for name, image in staged.items()}
    refs = {}
    for declaration in declarations:
        role = declaration.role
        pin = assets.IMAGE_PINS[role]
        image = staged.get("observability-" + role)
        if (
            declaration.target_vm_ids != expected[role]
            or declaration.local_name != "observability-" + role
            or declaration.source_ref != pin["source_ref"]
            or declaration.platform != "linux/amd64"
            or declaration.expected_config_digest != pin["config_digest"]
            or image is None
            or (declaration.owner, role) not in image.bindings
            or image.identity.platform != "linux/amd64"
            or image.identity.manifest_digest != declaration.source_manifest_digest
            or image.identity.config_digest != pin["config_digest"]
        ):
            raise ValueError(f"unverified monitoring image binding for {role}")
        refs[role] = verified_image_ref(
            declarations, verified, registry.loopback, declaration.owner, role,
            mapped_repository=registry.destination(declaration)
        )
    context.forwards.assert_live()
    return controller, guests, names, refs


def _guards(inventory):
    """Include every cluster/outside-monitoring write, including nested RBAC lists."""
    result = [dict(row) for row in inventory if row["namespace"] != "monitoring"]
    result.extend(
        {"api_version": "v1", "kind": kind, "namespace": "kube-system", "name": "kubelet"}
        for kind in ("Service", "Endpoints")
    )
    for row in result:
        group = row["api_version"].partition("/")[0] if "/" in row["api_version"] else ""
        row["resource"] = row["kind"].lower() + ("." + group if group else "") + "/" + row["name"]
    return result


def _record(context, name, document):
    write_private_receipt(
        context.evidence_root / name, canonical_json(document) + b"\n", "observability evidence"
    )


def _failure(context, name, primary, **details):
    try:
        _record(context, name, {"status": "failed", "failure": str(primary), **details})
    except BaseException as secondary:
        primary.add_note(f"Observability evidence publication failed: {secondary!r}")


def prepare(context):
    """Prepare local immutable inputs before any software playbook or cluster query."""
    try:
        controller, guests, names, refs = _bindings(context)
        _record(
            context, "preparation.json", {"status": "preparing", "commit": assets.SOURCE_COMMIT}
        )
        source = assets.read_archive(assets.fetch_source())
        inventory = assets.manifest_inventory(source)
        if inventory != assets.SOURCE_OBJECTS:
            raise ValueError("monitoring source object inventory differs from the exact release")
        controller_name = controller.name.replace("_", "")
        workers = tuple(name for name in names if name != controller_name)
        rendered = assets.render_manifests(source, refs, tuple(names), workers)
        tree = context.scratch / "prepared"
        tree.mkdir(mode=0o700)
        for name, raw in rendered.items():
            write_private_receipt(tree / name, raw, "prepared monitoring manifest")
        provenance = {
            "commit": assets.SOURCE_COMMIT,
            "archive_sha256": assets.ARCHIVE_SHA256,
            "archive_size": assets.ARCHIVE_SIZE,
            "source_files": assets.SOURCE_FILES,
            "rendered_files": {
                name: hashlib.sha256(raw).hexdigest() for name, raw in rendered.items()
            },
            "images": refs,
            "nodes": names,
            "objects": inventory,
        }
        _record(context, "source.json", provenance)
        write_private_receipt(
            tree / "source.json", canonical_json(provenance) + b"\n", "source proof"
        )
        remote = "/run/continuum-observability-" + uuid4().hex
        variables = {
            "rm_k8s_observability_prepared_source": str(tree),
            "rm_k8s_observability_evidence_root": str(context.evidence_root),
            "rm_k8s_observability_path": remote,
            "rm_k8s_observability_cloud_ip": controller.ip,
            "rm_k8s_observability_cloud_ip_external": controller.ip,
            "rm_k8s_observability_expected_nodes": names,
            "rm_k8s_observability_absent_objects": _guards(inventory),
            "rm_k8s_observability_crds": [
                row["name"] for row in inventory if row["kind"] == "CustomResourceDefinition"
            ],
        }
        hosts = {
            f"vm_{controller.vm_id}": {
                "ansible_host": controller.ip,
                "ansible_user": guest_login_name(controller.name),
                "ansible_ssh_private_key_file": str(context.ssh_key),
            }
        }
        ansible_inventory = {
            "all": {"vars": variables, "children": {"cloudcontroller": {"hosts": hosts}}}
        }
        _record(
            context,
            "preparation.json",
            {
                "status": "prepared",
                "commit": assets.SOURCE_COMMIT,
                "guest_ids": [guest.vm_id for guest in guests],
            },
        )
    except BaseException as primary:
        _failure(context, "preparation.json", primary)
        raise

    def observe(snapshot, attempt):
        for name, arguments in (
            ("version", ("version", "-o", "json")),
            ("nodes", ("get", "nodes", "-o", "json")),
            (
                "objects",
                (
                    "-n",
                    "monitoring",
                    "get",
                    "deployments,replicasets,statefulsets,"
                    "pods,daemonsets,prometheuses.monitoring.coreos.com,"
                    "alertmanagers.monitoring.coreos.com",
                    "-o",
                    "json",
                ),
            ),
        ):
            context.forwards.assert_live()
            command = [
                "ssh",
                *scoped_ssh_options(context.known_hosts),
                "-i",
                str(context.ssh_key),
                "--",
                f"{guest_login_name(controller.name)}@{controller.ip}",
                "kubectl",
                "--request-timeout=10s",
                *arguments,
            ]
            output, errors = context.runner.run_command(command, check=False, timeout_seconds=30)
            response = {"transport": "decoded lines", "stdout": output, "stderr": errors}
            _record(context, f"observations/{attempt:03d}/{name}.response.json", response)
            _record(context, name + ".response.json", response)
            if errors:
                raise ValueError(f"observability {name} query failed")
            snapshot[name] = json.loads("\n".join(output))

    def after_action(index):
        snapshot = {}
        try:
            if index != 0:
                raise ValueError("unexpected observability action ordinal")
            deadline = time.monotonic() + _READY_SECONDS
            attempt = 0
            while True:
                snapshot = {}
                observe(snapshot, attempt)
                try:
                    check_observation(snapshot, names, controller_name, refs, assets.IMAGE_PINS)
                    break
                except ReadinessPending as pending:
                    _record(
                        context,
                        f"observations/{attempt:03d}/readiness.json",
                        {"status": "pending", "detail": str(pending)},
                    )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"observability readiness timed out: {pending}"
                        ) from pending
                    time.sleep(min(5, remaining))
                    attempt += 1
            context.forwards.assert_live()
            _record(
                context,
                "verification.json",
                {
                    "status": "verified",
                    "nodes": names,
                    "pod_count": 11 + len(names),
                    "images": refs,
                    "attempts": attempt + 1,
                },
            )
        except BaseException as primary:
            _failure(context, "verification.json", primary, snapshot=snapshot)
            raise

    return PreparedSoftware((ansible_inventory,), after_action)


def _owner(child, parent):
    refs = [
        ref for ref in child["metadata"].get("ownerReferences", []) if ref.get("controller") is True
    ]
    return (
        len(refs) == 1
        and refs[0].get("kind") == parent["kind"]
        and (refs[0].get("uid"), refs[0].get("name"))
        == (parent["metadata"]["uid"], parent["metadata"]["name"])
    )


def _pod_images(pod, roles, refs, pins, pending, *, generated=False):
    sections = [("containers", "containerStatuses", roles)]
    if generated:
        sections.append(
            (
                "initContainers",
                "initContainerStatuses",
                {"init-config-reloader": "prometheus-config-reloader"},
            )
        )
    elif pod["spec"].get("initContainers"):
        raise ValueError("unexpected monitoring init container")
    for spec_key, status_key, expected in sections:
        declared = pod["spec"].get(spec_key, [])
        statuses = pod["status"].get(status_key, [])
        if (
            len(declared) != len(expected)
            or {row["name"] for row in declared} != set(expected)
            or len({row["name"] for row in statuses}) != len(statuses)
            or not {row["name"] for row in statuses} <= set(expected)
        ):
            raise ValueError("unexpected monitoring container/status set")
        for row in declared:
            if row["image"] != refs[expected[row["name"]]]:
                raise ValueError(
                    "monitoring container spec image differs from its verified binding"
                )
        if len(statuses) < len(expected):
            pending.append("monitoring container statuses are not available")
        for row in statuses:
            role = expected[row["name"]]
            if row.get("imageID") and row["imageID"] not in {
                refs[role],
                pins[role]["config_digest"],
            }:
                raise ValueError(
                    "monitoring observed image identity differs from its verified binding"
                )
            state = row.get("state", {})
            if len(state) != 1 or not set(state) <= {"running", "waiting", "terminated"}:
                raise ValueError("malformed monitoring container state")
            if spec_key == "initContainers":
                if "terminated" not in state:
                    pending.append("monitoring init container is not complete")
                elif state["terminated"].get("exitCode") != 0:
                    raise ValueError("monitoring init container did not complete successfully")
                elif not row.get("imageID"):
                    raise ValueError("completed monitoring init container has no image identity")
            elif "terminated" in state:
                raise ValueError("monitoring service container terminated")
            elif row.get("ready") is not True or "running" not in state:
                pending.append("monitoring container is not ready and running")
            elif not row.get("imageID"):
                raise ValueError("ready monitoring container has no image identity")


def _ready_count(actual, expected, pending, label):
    actual = 0 if actual is None else actual
    if type(actual) is not int or not 0 <= actual <= expected:
        raise ValueError(f"invalid or excessive monitoring {label}")
    if actual < expected:
        pending.append(f"monitoring {label} are not ready")


def _placement(spec, names):
    if spec.get("affinity", {}).get("nodeAffinity") != assets.node_affinity(tuple(names)):
        raise ValueError("monitoring hostname affinity differs from its exact assignment")


def _daemon_placement(spec, names):
    """Validate the v1.27 DaemonSet controller's single-target Pod affinity rewrite."""
    actual = spec.get("affinity", {}).get("nodeAffinity")
    targets = [
        name
        for name in names
        if actual
        == {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [
                    {
                        "matchFields": [
                            {
                                "key": "metadata.name",
                                "operator": "In",
                                "values": [name],
                            }
                        ]
                    }
                ],
            },
        }
    ]
    if len(targets) != 1 or (spec.get("nodeName") is not None and spec["nodeName"] != targets[0]):
        raise ValueError("monitoring DaemonSet Pod target affinity differs from its assigned node")


def check_observation(snapshot, names, controller_name, refs, pins):
    """Require the exact finite current controller chains, replicas, nodes and pod images."""
    server = snapshot["version"]["serverVersion"]
    if server.get("major") != "1" or server.get("minor") != "27":
        raise ValueError("the pinned monitoring source requires qualified Kubernetes 1.27")
    pending = []
    nodes = snapshot["nodes"]["items"]
    seen_nodes = {row["metadata"]["name"] for row in nodes}
    if len(nodes) != len(seen_nodes) or not seen_nodes <= set(names):
        raise ValueError("monitoring cluster nodes differ from the bound provider")
    if seen_nodes != set(names):
        pending.append("monitoring expected nodes are missing")
    for row in nodes:
        if [
            address["address"]
            for address in row["status"]["addresses"]
            if address["type"] == "InternalIP"
        ] != [names[row["metadata"]["name"]]]:
            raise ValueError("monitoring node address differs from admitted identities")
        if not any(
            condition["type"] == "Ready" and condition["status"] == "True"
            for condition in row["status"]["conditions"]
        ):
            pending.append("monitoring node is not Ready")
    objects = snapshot["objects"]["items"]
    indexed, uids = {}, set()
    for row in objects:
        meta = row["metadata"]
        key = row["kind"], meta["name"]
        uid = meta.get("uid")
        if (
            meta.get("namespace") != "monitoring"
            or not isinstance(uid, str)
            or str(UUID(uid)) != uid
            or uid in uids
            or key in indexed
            or meta.get("deletionTimestamp")
        ):
            raise ValueError("invalid or duplicate monitoring object identity")
        indexed[key] = row
        uids.add(uid)
    expected_roots = {
        (kind, name): containers for kind, name, containers in assets.WORKLOADS.values()
    }
    actual_roots = {
        key
        for key in indexed
        if key[0] in {"Deployment", "DaemonSet", "Prometheus", "Alertmanager"}
    }
    if not actual_roots <= set(expected_roots):
        raise ValueError("monitoring controller set differs from the release")
    if actual_roots != set(expected_roots):
        pending.append("monitoring expected controllers are missing")
    roots = {}
    workers = tuple(name for name in names if name != controller_name)
    for key, roles in expected_roots.items():
        if key not in indexed:
            continue
        row = indexed[key]
        count = len(names) if key[0] == "DaemonSet" else _REPLICAS[key[1]]
        if key[0] == "DaemonSet":
            for field in ("desiredNumberScheduled", "numberReady", "updatedNumberScheduled"):
                _ready_count(row.get("status", {}).get(field), count, pending, field)
        else:
            if row["spec"].get("replicas") != count:
                raise ValueError("monitoring desired replicas differ from the release")
            status = row.get("status", {})
            _ready_count(
                status.get("readyReplicas", status.get("availableReplicas")),
                count,
                pending,
                "replicas",
            )
        spec = (
            row["spec"]
            if key[0] in {"Prometheus", "Alertmanager"}
            else row["spec"]["template"]["spec"]
        )
        _placement(spec, tuple(names) if key[0] == "DaemonSet" else workers)
        if key[0] in {"Prometheus", "Alertmanager"}:
            if spec.get("image") != refs[next(iter(roles.values()))]:
                raise ValueError("monitoring operand desired image differs")
        else:
            if len(spec.get("containers", [])) != len(roles) or {
                c["name"]: c["image"] for c in spec["containers"]
            } != {name: refs[role] for name, role in roles.items()}:
                raise ValueError("monitoring desired container images differ")
            if key[1] == "prometheus-operator":
                (operator,) = (c for c in spec["containers"] if c["name"] == "prometheus-operator")
                if (
                    operator.get("args", []).count(
                        "--prometheus-config-reloader=" + refs["prometheus-config-reloader"]
                    )
                    != 1
                ):
                    raise ValueError("monitoring desired reloader image differs")
        roots[row["metadata"]["uid"]] = (row, roles, count)
    counted, children, exporter_nodes = Counter(), Counter(), []
    for row in objects:
        kind = row["kind"]
        if kind in {"ReplicaSet", "StatefulSet"}:
            parents = [parent for parent, _roles, _count in roots.values() if _owner(row, parent)]
            allowed = {"Deployment"} if kind == "ReplicaSet" else {"Prometheus", "Alertmanager"}
            if len(parents) != 1 or parents[0]["kind"] not in allowed:
                raise ValueError("monitoring generated controller ownership differs")
            children[parents[0]["metadata"]["uid"]] += 1
            if kind == "StatefulSet":
                expected = _REPLICAS[parents[0]["metadata"]["name"]]
                if row["spec"].get("replicas") != expected:
                    raise ValueError("monitoring StatefulSet desired replicas differ")
                _ready_count(
                    row.get("status", {}).get("readyReplicas"),
                    expected,
                    pending,
                    "StatefulSet replicas",
                )
        elif kind == "Pod":
            parents = [
                parent
                for parent in objects
                if parent["kind"] in {"ReplicaSet", "StatefulSet", "DaemonSet"}
                and _owner(row, parent)
            ]
            if len(parents) != 1:
                raise ValueError("monitoring Pod controller ownership differs")
            parent = parents[0]
            if parent["kind"] == "DaemonSet":
                root = parent
            else:
                candidates = [
                    candidate
                    for candidate, _roles, _count in roots.values()
                    if _owner(parent, candidate)
                ]
                if len(candidates) != 1:
                    raise ValueError("monitoring Pod root ownership differs")
                root = candidates[0]
            _root, roles, _count = roots[root["metadata"]["uid"]]
            generated = root["kind"] in {"Prometheus", "Alertmanager"}
            if root["kind"] == "DaemonSet":
                _daemon_placement(row["spec"], names)
            else:
                _placement(row["spec"], workers)
            expected = dict(roles)
            if generated:
                expected["config-reloader"] = "prometheus-config-reloader"
            _pod_images(row, expected, refs, pins, pending, generated=generated)
            node = row["spec"].get("nodeName")
            if (node and node not in names) or (
                root["kind"] != "DaemonSet" and node == controller_name
            ):
                raise ValueError("monitoring Pod readiness or assigned placement differs")
            if row["status"].get("phase") not in {"Running", "Pending"}:
                raise ValueError("monitoring Pod has an unexpected phase")
            if not node or row["status"].get("phase") != "Running":
                pending.append("monitoring Pod is not scheduled and running")
            counted[root["metadata"]["uid"]] += 1
            if root["kind"] == "DaemonSet" and node:
                exporter_nodes.append(node)
        elif kind not in {"Deployment", "DaemonSet", "Prometheus", "Alertmanager"}:
            raise ValueError("unexpected monitoring observation kind")
    if len(set(exporter_nodes)) != len(exporter_nodes) or not set(exporter_nodes) <= set(names):
        raise ValueError("monitoring DaemonSet node coverage differs")
    if set(exporter_nodes) != set(names):
        pending.append("monitoring DaemonSet Pods are missing")
    for uid, (row, _roles, count) in roots.items():
        _ready_count(counted[uid], count, pending, "Pod counts")
        _ready_count(
            children[uid], 0 if row["kind"] == "DaemonSet" else 1, pending, "generated controllers"
        )
    if pending:
        raise ReadinessPending("; ".join(sorted(set(pending))))


RUNTIME = SoftwareRuntime("observability", preflight, base_recipe, prepare)
