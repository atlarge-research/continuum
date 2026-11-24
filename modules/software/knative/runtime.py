"""Own pinned Knative installation inputs and native fresh-platform verification."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
import hashlib
import json
from ipaddress import IPv4Address
import os
import re
import stat
import time
from uuid import UUID, uuid4

import yaml

from infrastructure.pinned_image_registry import (
    OwnedRegistry, SharedRegistry, PreparedImageBatch, StagedImage,
)
from infrastructure.registry_forwarding import RegistryForwards
from infrastructure.qemu.qemu import BaseRecipe
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import ImageDeclaration, verified_image_ref
from input.configuration.resolved_experiment import ModuleIdentity
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.runtime_dispatch import (
    PreparedSoftware, RetainedSoftwareEvidence, SoftwareContext, SoftwareRuntime,
)
from modules.software.phase_execution import retained_query
from modules.software.knative.descriptor import validate_binding
from modules.software.knative import runtime_assets as assets
from modules.software.knative import observations
from modules.software.kubernetes.runtime_assets import check_cri_image
from resource_manager.owned_plan import OwnedAction, PlaybookAction

_PLAYBOOK = "modules/software/knative/install.yml"
_NODE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _action(selection, controllers, actions):
    owner = ModuleIdentity(ModuleKind.SOFTWARE, selection.id)
    if len(actions) != 1:
        raise ValueError("Knative preparation requires one controller-only owned action")
    entry, = actions
    if (not isinstance(entry, OwnedAction) or entry.owner != owner
        or entry.owner_type != "knative" or not isinstance(entry.action, PlaybookAction)):
        raise ValueError("Knative preparation requires its exact controller-only action")
    if (entry.action.playbook != _PLAYBOOK or entry.action.vm_ids != controllers
        or entry.action.extra_vars):
        raise ValueError("Knative preparation requires its exact controller-only action")


def preflight(experiment, plan, selection, actions):
    """Admit the qualified finite provider and exact installation/image obligations."""
    provider = validate_binding(experiment, selection)
    if provider.config.get("kube_version") != "v1.35.0":
        raise ValueError("Knative runtime requires the selected Kubernetes 1.35 cohort")
    resources = tuple(vm for vm in experiment.infrastructure.resources
                      if vm.vm_id in selection.assigned_vm_ids)
    controllers, _workers = assets.resource_groups(selection, resources)
    _action(selection, controllers, actions)
    phase, = (phase for phase in plan.phases if phase.phase == "software")
    owner = "software.module:" + selection.id
    expected = assets.image_declarations(selection, owner, resources, actions)
    actual = tuple(image for image in phase.images if image.owner == owner)
    if sorted(actual, key=lambda image: image.role) != list(expected):
        raise ValueError("Knative requires its complete exact seven planned images")


def base_recipe(_selection, _authority):
    """The add-on installs no base packages; core supplies the guest interpreter identity."""
    return BaseRecipe((), {})


@dataclass(frozen=True)
class KnativeInstallation:
    """Prepared bytes and admitted identities. Runtime qualification remains separate."""

    manifests: tuple
    inventory: tuple
    sources: tuple
    images: tuple
    guests: tuple[GuestBinding, ...]
    controller_vm_ids: tuple[int, ...]
    worker_vm_ids: tuple[int, ...]
    registry_identity: tuple


def _selection(context, experiment):
    if (context.selection.descriptor.name != "knative"
        or context.selection.descriptor.kind != ModuleKind.SOFTWARE):
        raise ValueError("Knative preparation requires the canonical selected owner")
    selection = context.selection
    if experiment is None:
        assigned = context.assigned_guests
        if (not assigned or any(not isinstance(guest, GuestBinding) for guest in assigned)
            or tuple(guest.vm_id for guest in assigned) != selection.assigned_vm_ids
            or len(context.targets) != 1):
            raise ValueError("Knative runtime preparation requires exact assigned guest bindings")
        if (context.targets[0][0].tier != "cloud"
            or context.targets[0][0].tags.get("role") != "controller"
            or context.targets[0][0].vm_id != context.targets[0][1].vm_id):
            raise ValueError("Knative runtime preparation requires exact assigned guest bindings")
        controllers = (context.targets[0][0].vm_id,)
        workers = tuple(vm_id for vm_id in selection.assigned_vm_ids if vm_id not in controllers)
    else:
        candidates = tuple(module for module in experiment.software if module.id == selection.id)
        if candidates != (selection,):
            raise ValueError("Knative preparation requires the canonical selected owner")
        validate_binding(experiment, selection)
        resources = tuple(vm for vm in experiment.infrastructure.resources
                          if vm.vm_id in selection.assigned_vm_ids)
        controllers, workers = assets.resource_groups(selection, resources)
        if tuple(resource for resource, _guest in context.targets) != tuple(
            resource for resource in resources if resource.vm_id in controllers
        ):
            raise ValueError("Knative action resources differ from the exact provider controller")
    _action(selection, controllers, context.actions)
    return selection, controllers, workers


def _guests(context, ids, controllers):
    forwards = context.forwards
    if not isinstance(forwards, RegistryForwards):
        raise ValueError("Knative requires typed active registry forwards")
    registry = forwards.registry
    if (not isinstance(registry, (OwnedRegistry, SharedRegistry))
        or (isinstance(registry, OwnedRegistry) and registry.listener_nonce is None)
        or registry.loopback != registry.guest_authority):
        raise ValueError("Knative requires its owned forwarded loopback registry")
    if any(not isinstance(guest, GuestBinding) for guest in forwards.guests):
        raise ValueError("Knative requires typed admitted forwarded guests")
    forwarded = {guest.vm_id: guest for guest in forwards.guests}
    if len(forwarded) != len(forwards.guests) or not set(ids) <= set(forwarded):
        raise ValueError("Knative forwards do not cover the complete selected provider")
    expected = tuple(forwarded[vm_id] for vm_id in controllers)
    if tuple(guest for _resource, guest in context.targets) != expected:
        raise ValueError("Knative controller action differs from its admitted forward binding")
    guests = tuple(forwarded[vm_id] for vm_id in ids)
    if context.assigned_guests and context.assigned_guests != guests:
        raise ValueError("Knative assigned guests differ from their actual forward bindings")
    names, addresses, uuids = set(), set(), set()
    for guest in guests:
        name = guest.name.replace("_", "")
        if (_NODE.fullmatch(name) is None or str(IPv4Address(guest.ip)) != guest.ip
            or str(UUID(guest.uuid)) != guest.uuid):
            raise ValueError("Knative guest names, addresses or UUIDs are ambiguous")
        if name in names or guest.ip in addresses or guest.uuid in uuids:
            raise ValueError("Knative guest names, addresses or UUIDs are ambiguous")
        names.add(name)
        addresses.add(guest.ip)
        uuids.add(guest.uuid)
    forwards.assert_live()
    return guests, registry


def _images(context, selection, controllers, workers, registry):
    owner = "software.module:" + selection.id
    if any(not isinstance(image, ImageDeclaration) for image in context.images):
        raise ValueError("Invalid phase image declaration")
    selected = tuple(image for image in context.images if image.owner == owner)
    expected = assets.group_image_declarations(selection, owner, controllers, workers)
    if (len(selected) != len(expected)
        or sorted(selected, key=lambda image: image.role) != list(expected)):
        raise ValueError("Knative requires its exact seven declared image obligations")
    aliases = {image.local_name: image for image in selected}
    staged = {}
    for image in context.staged_images:
        if not isinstance(image, StagedImage):
            raise ValueError("Invalid phase staged image")
        claims = tuple(role for binding_owner, role in image.bindings if binding_owner == owner)
        if not claims and image.local_name not in aliases:
            continue
        declaration = aliases.get(image.local_name)
        if declaration is None or claims != (declaration.role,) or image.local_name in staged:
            raise ValueError("Unverified or impersonated Knative staged image binding")
        if (image.identity.platform != declaration.platform
            or image.identity.manifest_digest != declaration.source_manifest_digest
            or image.identity.config_digest != declaration.expected_config_digest):
            raise ValueError("Unverified or impersonated Knative staged image binding")
        staged[image.local_name] = image
    if set(staged) != set(aliases):
        raise ValueError("Knative staged images do not cover every declared role")
    verified = {alias: image.immutable_ref for alias, image in staged.items()}
    images = tuple((declaration.role, verified_image_ref(
        selected, verified, registry.loopback, owner, declaration.role,
        mapped_repository=registry.destination(declaration)),
        declaration.expected_config_digest, declaration.target_vm_ids)
        for declaration in expected)
    return images


def prepare_installation(context, *, source_files, experiment=None):
    """Bind exact source bytes to admitted owner, provider, guests and staged images.

    The caller supplies verified source members and either the resolved experiment
    for offline preparation or the core's exact full assigned guest bindings.
    Current action targets contain only the controller. Phase image inputs and the
    live forwarding set may also contain legitimate other owners and participants.
    """
    if not isinstance(context, SoftwareContext):
        raise ValueError("Knative preparation requires a software context")
    if not isinstance(source_files, Mapping) or set(source_files) != set(assets.SOURCE["files"]):
        raise ValueError("Knative requires its exact source member set")
    source_files = {name: source_files[name] for name in sorted(assets.SOURCE["files"])}
    selection, controllers, workers = _selection(context, experiment)
    guests, registry = _guests(context, selection.assigned_vm_ids, controllers)
    images = _images(context, selection, controllers, workers, registry)
    placement = {
        "controllers": tuple(guest.name.replace("_", "") for guest in guests
                             if guest.vm_id in controllers),
        "workers": tuple(guest.name.replace("_", "") for guest in guests
                         if guest.vm_id in workers),
    }
    placement["platform_nodes"] = placement["controllers"]
    rendered, inventory = assets.render_manifests(
        source_files, {role: ref for role, ref, _config, _targets in images}, placement,
        selection.config["image_pins"],
    )
    sources = tuple((name, len(raw), hashlib.sha256(raw).hexdigest())
                    for name, raw in sorted(source_files.items()))
    context.forwards.assert_live()
    return KnativeInstallation(tuple(sorted(rendered.items())), inventory, sources, images,
        guests, controllers, workers, (registry.loopback, registry.guest_authority,
                                      registry.daemon_id, registry.listener_nonce))


def _record(context, name, value):
    path = context.evidence_root / name
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = value if isinstance(value, bytes) else canonical_json(value) + b"\n"
    write_private_receipt(path, raw, "Knative module evidence")


def _prewarm_images(context, installation):
    """Pull fresh installation inputs only; retained verification never calls this."""
    context.forwards.assert_live()
    _verify_provider(installation, partial(retained_query, context))
    for _role, reference, _config, targets in installation.images:
        for guest in installation.guests:
            if guest.vm_id in targets:
                context.forwards.assert_live()
                retained_query(context, guest, ("sudo", "-n", "crictl", "pull", reference),
                               timeout=120)


def _verify_provider(installation, query):
    """Check actual provider version and assigned node identities before image effects."""
    controller, = (guest for guest in installation.guests
                   if guest.vm_id in installation.controller_vm_ids)
    version = json.loads("\n".join(query(controller,
        ("kubectl", "--request-timeout=10s", "version", "-o", "json"))))
    if any(version[side]["gitVersion"] != "v1.35.0"
           for side in ("clientVersion", "serverVersion")):
        raise ValueError("Knative installed provider version differs")
    nodes = json.loads("\n".join(query(controller,
        ("kubectl", "--request-timeout=10s", "get", "nodes", "-o", "json"))))
    observations.verify_nodes(nodes, installation.guests)


def _verify_platform(context, installation, documents, *, retained=False, query=None):
    """Observe platform resources; retained verification never pulls or repairs them."""
    controller, = (guest for guest in installation.guests
                   if guest.vm_id in installation.controller_vm_ids)
    if query is None:
        query = partial(retained_query, context)

    def json_query(guest, arguments):
        return json.loads("\n".join(query(guest, arguments)))

    def kubectl(*arguments):
        return json_query(controller,
                          ("kubectl", "--request-timeout=10s", *arguments, "-o", "json"))

    _verify_provider(installation, query)
    for _role, reference, config_digest, targets in installation.images:
        for guest in installation.guests:
            if guest.vm_id not in targets:
                continue
            actual = json_query(guest,
                                ("sudo", "-n", "crictl", "inspecti", "-o", "json", reference))
            check_cri_image(actual, reference, config_digest)
    deadline = time.monotonic() + 600
    while True:
        snapshot = {kind: [] for kind in
                    ("deployments", "replicasets", "pods", "services", "endpointslices")}
        for namespace in ("knative-serving", "kourier-system"):
            for kind in snapshot:
                snapshot[kind].extend(kubectl("get", kind, "-n", namespace)["items"])
        try:
            proof = observations.verify_workloads(documents, snapshot,
                                                  controller.name.replace("_", ""))
            break
        except observations.ReadinessPending:
            if retained or time.monotonic() >= deadline:
                raise
            time.sleep(5)
    refs = {reference: config for _role, reference, config, _targets in installation.images}
    for container in proof["containers"]:
        actual = json_query(controller, ("sudo", "-n", "crictl", "inspect", "-o", "json",
                                          container["container_id"]))
        observations.verify_container(actual, container, refs[container["container"]["image"]])
    queue_ref, = (reference for role, reference, _config, _targets in installation.images
                  if role == "queue-proxy")
    queue = kubectl("get", "images.caching.internal.knative.dev", "queue-proxy",
                    "-n", "knative-serving")
    config = kubectl("get", "configmap", "config-deployment", "-n", "knative-serving")
    network = kubectl("get", "configmap", "config-network", "-n", "knative-serving")
    features = kubectl("get", "configmap", "config-features", "-n", "knative-serving")
    domain = kubectl("get", "configmap", "config-domain", "-n", "knative-serving")
    domains = {key: value for key, value in domain["data"].items() if not key.startswith("_")}
    if (queue["spec"]["image"] != queue_ref
        or config["data"]["queue-sidecar-image"] != queue_ref
        or network["data"]["ingress-class"] != "kourier.ingress.networking.knative.dev"
        or features["data"].get("kubernetes.podspec-affinity") != "enabled"
        or domains != {assets.ROUTE_DOMAIN: ""}):
        raise ValueError("Knative queue or ingress configuration differs")
    observations.verify_nodes(kubectl("get", "nodes"), installation.guests)
    _record(context, "platform-verification.json", {
        "deployments": proof["deployments"], "containers": proof["containers"],
        "queue_image_uid": queue["metadata"]["uid"],
        "queue_image_prepared_on": [] if retained else list(context.selection.assigned_vm_ids),
        "queue_image_verified_on": list(context.selection.assigned_vm_ids),
        "serving_revision_verified": False, "retained_continuation_verified": retained,
        "resource_claim": "native configured limits; no kernel enforcement or usage claim",
    })


def prepare(context):
    """Prepare immutable local manifests; provider installation precedes all guest queries."""
    sources = assets.fetch_sources()
    installation = prepare_installation(context, source_files=sources)
    tree = context.scratch / "prepared"
    tree.mkdir(mode=0o700)
    for directory in ("crds", "manifests", "certificates"):
        (tree / directory).mkdir(mode=0o700)
    documents = {}
    for name, raw in installation.manifests:
        document = yaml.safe_load(raw)
        documents[name] = document
        directory = {"CustomResourceDefinition": "crds", "Certificate": "certificates"}.get(
            document["kind"], "manifests")
        write_private_receipt(tree / directory / name, raw, "prepared Knative manifest")
        _record(context, f"rendered/{directory}/{name}", raw)
    for name, raw in sources.items():
        _record(context, "sources/" + name, raw)
    _record(context, "source.json", {
        "serving_commit": assets.SOURCE.get("serving_commit"),
        "kourier_commit": assets.SOURCE.get("kourier_commit"),
        "sources": [{"name": name, "bytes": size, "sha256": digest,
                     "url": assets.SOURCE["files"][name].get("url")}
                    for name, size, digest in installation.sources],
        "rendered": [{"name": name, "bytes": len(raw),
                      "sha256": hashlib.sha256(raw).hexdigest()}
                     for name, raw in installation.manifests],
        "images": installation.images, "inventory": installation.inventory,
        "guests": [{"vm_id": guest.vm_id, "name": guest.name, "ip": guest.ip,
                    "uuid": guest.uuid} for guest in installation.guests],
    })
    controller, = (guest for guest in installation.guests
                    if guest.vm_id in installation.controller_vm_ids)
    namespaces = sorted({namespace for _group, _kind, namespace, _name in installation.inventory
                         if namespace} | {name for _group, kind, _namespace, name
                                          in installation.inventory if kind == "Namespace"})
    guards = [kind.lower() + ("." + group if group else "") + "/" + name
              for group, kind, namespace, name in installation.inventory
              if not namespace and kind != "Namespace"]
    variables = {
        "continuum_knative_prepared": str(tree),
        "continuum_knative_remote": "/run/continuum-knative-" + uuid4().hex,
        "continuum_knative_evidence": str(context.evidence_root),
        "continuum_knative_namespaces": namespaces,
        "continuum_knative_cluster_guards": guards,
        "continuum_knative_expected_nodes": {
            guest.name.replace("_", ""): guest.ip for guest in installation.guests
        },
        "continuum_knative_expected_uuids": {
            guest.name.replace("_", ""): guest.uuid for guest in installation.guests
        },
        "continuum_knative_crds": [name for _group, kind, _namespace, name
                                   in installation.inventory
                                   if kind == "CustomResourceDefinition"],
    }
    inventory = {"all": {"vars": variables, "children": {"cloudcontroller": {"hosts": {
        f"vm_{controller.vm_id}": {
            "ansible_host": controller.ip, "ansible_user": guest_login_name(controller.name),
            "ansible_ssh_private_key_file": str(context.ssh_key),
        },
    }}}}}

    def after_action(index):
        if index != 0:
            raise ValueError("Knative has exactly one installation action")
        context.forwards.assert_live()
        _prewarm_images(context, installation)
        _verify_platform(context, installation, documents)

    return PreparedSoftware((inventory,), after_action)


def _retained_installation(context, prior):
    """Bind installed identities to the predecessor without creating transport authority."""
    if (not isinstance(prior, RetainedSoftwareEvidence)
        or not isinstance(prior.images, PreparedImageBatch)
        or context.forwards is not None or context.staged_images):
        raise ValueError("Knative retained verification requires unstaged predecessor metadata")
    authority = prior.registry_authority
    match = re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", authority)
    if match is None or not 1024 <= int(match[1]) <= 65535:
        raise ValueError("Knative retained registry authority differs")
    selection, controllers, workers = _selection(context, prior.prior.experiment)
    if validate_binding(prior.prior.experiment, selection).config.get("kube_version") != "v1.35.0":
        raise ValueError("Knative retained provider version differs")
    guests = context.assigned_guests
    previous = {guest.vm_id: guest for guest in prior.state.guests}
    if (tuple(guest.vm_id for guest in guests) != selection.assigned_vm_ids
        or any(previous.get(guest.vm_id) != guest for guest in guests)
        or len(previous) != len(prior.state.guests)):
        raise ValueError("Knative retained guests differ from their predecessor")
    phase, = (item for item in prior.prior.plan.phases if item.phase == "software")
    if prior.images.declarations != phase.images:
        raise ValueError("Knative retained image metadata differs from the predecessor plan")
    expected = assets.group_image_declarations(selection, "software.module:" + selection.id,
                                                controllers, workers)
    for declarations in (context.images, phase.images):
        selected = tuple(row for row in declarations
                         if row.owner == "software.module:" + selection.id)
        if sorted(selected, key=lambda image: image.role) != list(expected):
            raise ValueError("Knative retained image obligations differ")
    images = []
    for declaration in expected:
        identity = prior.images.sources.get((declaration.source_ref, declaration.platform,
                                              declaration.expected_config_digest))
        if (identity is None or identity.platform != "linux/amd64"
            or identity.manifest_digest != declaration.source_manifest_digest
            or identity.config_digest != declaration.expected_config_digest):
            raise ValueError("Knative retained image identity differs")
        reference = authority + "/" + (
            SharedRegistry(authority, prior.registry_namespace, prior.images.declarations)
            .destination(declaration) if prior.registry_namespace is not None
            else declaration.local_name).partition(":")[0] + "@" + identity.manifest_digest
        images.append((declaration.role, reference, identity.config_digest,
                       declaration.target_vm_ids))
    index, = (index for index, module in enumerate(prior.prior.experiment.software)
              if module.id == selection.id)
    source_root = prior.directory / "software" / f"module-{index}" / "sources"
    sources = {}
    for name, expected_source in assets.SOURCE["files"].items():
        descriptor = os.open(source_root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size != expected_source["bytes"]):
                raise ValueError("Knative retained source is not its private pinned member")
            raw = stream.read(expected_source["bytes"] + 1)
        if (len(raw) != expected_source["bytes"]
            or hashlib.sha256(raw).hexdigest() != expected_source["sha256"]):
            raise ValueError("Knative retained source identity differs")
        sources[name] = raw
    placement = {"controllers": tuple(guest.name.replace("_", "") for guest in guests
                                      if guest.vm_id in controllers),
                 "workers": tuple(guest.name.replace("_", "") for guest in guests
                                  if guest.vm_id in workers)}
    placement["platform_nodes"] = placement["controllers"]
    rendered, inventory = assets.render_manifests(sources, {row[0]: row[1] for row in images},
                                                 placement, selection.config["image_pins"])
    installation = KnativeInstallation(tuple(sorted(rendered.items())), inventory,
        tuple((name, len(raw), hashlib.sha256(raw).hexdigest())
              for name, raw in sorted(sources.items())),
        tuple(images), guests, controllers, workers, (authority,))
    return installation


def verify_retained(context, prior_evidence):
    """Verify existing installed Knative through bounded read-only native observations."""
    deadline = time.monotonic() + 180

    def query(guest, arguments, *, timeout=30):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Retained Knative verification deadline exhausted")
        readonly = ((arguments[:2] == ("kubectl", "--request-timeout=10s")
                     and arguments[2] in {"get", "version"})
                    or (arguments[:3] == ("sudo", "-n", "crictl")
                        and arguments[3] in {"inspect", "inspecti"}))
        if not readonly:
            raise ValueError("Retained Knative operation is not read-only")
        if arguments[0] == "kubectl":
            kubeconfig = f"/home/{guest_login_name(guest.name)}/.kube/config"
            arguments = ("kubectl", "--kubeconfig=" + kubeconfig, *arguments[1:])
        else:
            endpoint = "unix:///run/containerd/containerd.sock"
            arguments = (*arguments[:3], "--runtime-endpoint=" + endpoint,
                         "--image-endpoint=" + endpoint, *arguments[3:])
        return retained_query(context, guest, arguments, timeout=min(timeout, remaining))

    installation = _retained_installation(context, prior_evidence)
    _record(context, "retained-source.json", {
        "predecessor_receipt_sha256": prior_evidence.receipt_sha256,
        "sources": installation.sources, "images": installation.images,
        "registry_authority": prior_evidence.registry_authority,
    })
    documents = {name: yaml.safe_load(raw) for name, raw in installation.manifests}
    _verify_platform(context, installation, documents, retained=True, query=query)


# Registration permits development qualification; native retained acceptance is separate.
RUNTIME = SoftwareRuntime("knative", preflight, base_recipe, prepare, verify_retained)
