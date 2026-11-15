"""Finite workload configuration and pure Knative object/route construction."""

from collections.abc import Mapping
from dataclasses import dataclass
import re
from urllib.parse import urlsplit

from input.configuration import validation_utils
from input.configuration.descriptor_discovery import resolve_image_pins
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import ImageDeclaration
from input.configuration.resolved_experiment import ModuleIdentity
from modules.benchmarks.image_classification.resources import allocations
from resource_manager.owned_plan import ModuleInvocation

PROCEDURE = "knative_image_classification"
SIGNAL_PROCEDURE = "knative_signal_classification"
CAPABILITY = "serverless.knative"
ENDPOINT_CAPABILITY = "capability.endpoint_runtime"
SERVICE = "image-classification"
QUEUE_RESOURCES = {"requests": {"cpu": "100m", "memory": "100Mi"},
                   "limits": {"cpu": "1", "memory": "256Mi"}}
_RESOURCE_KEYS = {"application_worker_cpu", "application_worker_memory",
                  "application_endpoint_cpu", "application_endpoint_memory"}
_INTEGER_OPTIONS = {"count": (150, 1, 10000), "timeout_seconds": (300, 1, 3600),
                    "threads": (1, 1, 64), "min_scale": (1, 1, 20), "max_scale": (1, 1, 20)}
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


def resolve_options(options, path, key):
    """Reject unbounded load or executable options before any image or guest effects."""
    validation_utils.fail_unknown_keys(path, key, options,
        _RESOURCE_KEYS | set(_INTEGER_OPTIONS) | {"frequency_hz", "image_pins"})
    result = {name: options.get(name) for name in _RESOURCE_KEYS}
    try:
        allocations(result)
    except ValueError as error:
        raise ValueError(f"{path}: {key}: {error}") from error
    for name, (default, minimum, maximum) in _INTEGER_OPTIONS.items():
        value = options.get(name, default)
        if not validation_utils.is_int(value) or not minimum <= value <= maximum:
            validation_utils.fail(path, f"{key}.{name}",
                                  f"expected an integer from {minimum} to {maximum}")
        result[name] = value
    frequency = options.get("frequency_hz", 5)
    if (not validation_utils.is_float_representable_number(frequency)
        or not .1 <= frequency <= 1000):
        validation_utils.fail(path, f"{key}.frequency_hz", "expected finite frequency 0.1–1000 Hz")
    if result["count"] / frequency > result["timeout_seconds"]:
        validation_utils.fail(path, key, "offered schedule exceeds the complete publisher deadline")
    if result["min_scale"] > result["max_scale"]:
        validation_utils.fail(path, key, "minimum scale exceeds maximum scale")
    result["frequency_hz"] = frequency
    result["image_pins"] = resolve_image_pins(options.get("image_pins"), path,
                                             key + ".image_pins", {"function", "publisher"})
    return result


def groups(selection, resources):
    """Bind the complete cloud assignment and explicit endpoint participants."""
    ids = [vm.vm_id for vm in resources]
    assigned = [vm for vm in resources if vm.vm_id in selection.assigned_vm_ids]
    if (len(ids) != len(set(ids))
        or len(selection.assigned_vm_ids) != len(set(selection.assigned_vm_ids))
        or {vm.vm_id for vm in assigned}
        != set(selection.assigned_vm_ids) or any(vm.tier != "cloud"
        or vm.tags.get("role") not in {"controller", "worker"} for vm in assigned)):
        raise ValueError("Knative classification requires its complete bound cloud provider")
    controllers = tuple(vm.vm_id for vm in assigned if vm.tags["role"] == "controller")
    workers = tuple(vm.vm_id for vm in assigned if vm.tags["role"] == "worker")
    endpoints = tuple(vm.vm_id for vm in resources if vm.tier == "endpoint")
    if len(controllers) != 1 or not workers or not endpoints:
        raise ValueError("Knative classification requires one controller, workers and endpoints")
    return controllers[0], workers, endpoints


@dataclass(frozen=True)
class PlannedScope:
    """Exact guest groups and the two provider-owned injected/runtime image obligations."""

    controller_id: int
    worker_ids: tuple[int, ...]
    endpoint_ids: tuple[int, ...]
    queue: ImageDeclaration
    pause: ImageDeclaration


def _provider(experiment, consumer, capability, assignment):
    bindings = [binding for binding in experiment.capability_bindings
                if binding.consumer == consumer and binding.capability == capability]
    if len(bindings) != 1 or len(bindings[0].providers) != 1:
        raise ValueError("Knative classification requires one exact bound provider")
    identity, = bindings[0].providers
    provider = next((module for module in experiment.software
                     if identity == ModuleIdentity(ModuleKind.SOFTWARE, module.id)), None)
    if (provider is None or capability not in provider.descriptor.provides
        or provider.assigned_vm_ids != assignment):
        raise ValueError("Knative classification requires the entire bound provider assignment")
    return provider


def planned_scope(experiment, plan, *, procedure=PROCEDURE):
    """Validate owned actions, both provider bindings and image obligations before effects."""
    service_name(procedure)
    selection = experiment.benchmark
    if (selection is None or selection.descriptor.name != procedure
        or plan.targets != experiment.run.targets or "benchmark" not in plan.targets):
        raise ValueError("Expected the selected Knative image classification benchmark")
    controller, workers, endpoints = groups(selection, experiment.infrastructure.resources)
    owner = ModuleIdentity(ModuleKind.BENCHMARK, selection.id)
    phase, = (phase for phase in plan.phases if phase.phase == "benchmark")
    expected_action = ModuleInvocation(tuple(sorted((controller, *workers, *endpoints))),
                                       ENDPOINT_CAPABILITY)
    if (len(phase.actions) != 1 or phase.actions[0].owner != owner
        or phase.actions[0].owner_type != procedure or phase.actions[0].action != expected_action):
        raise ValueError("Knative classification action differs from its exact assignment")
    expected = selection.descriptor.plan_images(selection, "benchmark.stage:" + selection.id,
                                               experiment.infrastructure.resources, phase.actions)
    if phase.images != expected:
        raise ValueError("Knative classification images differ from the finite pinned roles")
    serving = _provider(experiment, owner, CAPABILITY, selection.assigned_vm_ids)
    kube = _provider(experiment, ModuleIdentity(ModuleKind.SOFTWARE, serving.id),
                     "orchestrator.kubernetes", serving.assigned_vm_ids)
    if kube.config.get("kube_version") != "v1.35.0":
        raise ValueError("Knative classification requires the qualified modern Kubernetes cohort")
    software, = (phase for phase in plan.phases if phase.phase == "software")
    images = []
    for module, role in ((serving, "queue-proxy"), (kube, "pause")):
        found = [image for image in software.images
                 if image.owner == "software.module:" + module.id and image.role == role]
        if len(found) != 1 or found[0].target_vm_ids != selection.assigned_vm_ids:
            raise ValueError("Missing complete bound queue-proxy or pause image obligation")
        images.append(found[0])
    if not isinstance(selection.config, Mapping):
        raise ValueError("Invalid resolved Knative classification options")
    return PlannedScope(controller, workers, endpoints, images[0], images[1])


def service_name(procedure):
    """Admit only the two installed finite classification workloads."""
    names = {PROCEDURE: SERVICE, SIGNAL_PROCEDURE: "signal-classification"}
    if procedure not in names:
        raise ValueError("Unsupported Knative classification procedure")
    return names[procedure]


def labels(token, procedure=PROCEDURE):
    """Keep all created objects and publishers bound to one exact invocation."""
    if re.fullmatch(r"[0-9a-f]{32}", token) is None:
        raise ValueError("Invalid Knative classification invocation token")
    service_name(procedure)
    return {"continuum.io/run": token, "continuum.io/benchmark": procedure}


def service_manifest(namespace, token, worker_names, reference, options, *, procedure=PROCEDURE):
    """Preserve fixed image entrypoint assets and place inference only on admitted workers."""
    ownership = labels(token, procedure)
    if (namespace != "continuum-" + token or not worker_names
        or len(set(worker_names)) != len(worker_names)
        or any(_HOST.fullmatch(name) is None or "." in name for name in worker_names)):
        raise ValueError("Invalid invocation namespace or exact worker names")
    match = re.fullmatch(r"127\.0\.0\.1:([0-9]{4,5})/[a-z0-9./_-]+@sha256:[0-9a-f]{64}",
                         reference)
    if match is None or not 1024 <= int(match[1]) <= 65535:
        raise ValueError("Function requires an admitted immutable loopback image")
    allocation = allocations(options)["subscriber"]
    resources = {"cpu": allocation["cpu_quantity"], "memory": str(allocation["memory_bytes"])}
    annotations = {"autoscaling.knative.dev/min-scale": str(options["min_scale"]),
                   "autoscaling.knative.dev/max-scale": str(options["max_scale"]),
                   "autoscaling.knative.dev/target": "1",
                   "autoscaling.knative.dev/class": "kpa.autoscaling.knative.dev",
                   "autoscaling.knative.dev/metric": "concurrency"}
    for category, kind in (("requests", "request"), ("limits", "limit")):
        for resource, value in QUEUE_RESOURCES[category].items():
            annotations[f"queue.sidecar.serving.knative.dev/{resource}-resource-{kind}"] = value
    return {"apiVersion": "serving.knative.dev/v1", "kind": "Service",
        "metadata": {"name": service_name(procedure), "namespace": namespace, "labels": ownership},
        "spec": {"template": {"metadata": {"labels": ownership, "annotations": annotations},
            "spec": {"containerConcurrency": 1, "timeoutSeconds": 30,
                "affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [{"matchExpressions": [{"key": "kubernetes.io/hostname",
                        "operator": "In", "values": list(worker_names)}]}]}}},
                "containers": [{"name": "user-container", "image": reference,
                    **({"args": ["--threads", str(options["threads"])]}
                       if procedure == PROCEDURE else {}),
                    "ports": [{"name": "http1", "containerPort": 8080}],
                    "readinessProbe": {"httpGet": {"path": "/healthz", "port": 8080}},
                    "resources": {"requests": dict(resources), "limits": dict(resources)}}]}}}}


def route_host(value):
    """Admit the ready Service URL only as a Host header, never as a socket authority."""
    # pylint: disable=too-many-boolean-expressions
    if not isinstance(value, str) or any(ord(char) <= 32 for char in value):
        raise ValueError("Invalid Knative Service URL")
    url = urlsplit(value)
    if (url.scheme != "http" or not url.hostname or _HOST.fullmatch(url.hostname) is None
        or len(url.hostname) > 253 or url.netloc != url.hostname or url.path not in ("", "/")
        or url.query or url.fragment or "?" in value or "#" in value):
        raise ValueError("Knative Service URL must contain only its plain HTTP hostname")
    if any(not part or len(part) > 63 or part.startswith("-") or part.endswith("-")
           for part in url.hostname.split(".")):
        raise ValueError("Invalid Knative Service hostname labels")
    if url.hostname == "svc.cluster.local" or url.hostname.endswith(".svc.cluster.local"):
        raise ValueError("Cluster-local Knative URL is not exposed through external ingress")
    return url.hostname
