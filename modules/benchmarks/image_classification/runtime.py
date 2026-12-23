"""Execute the first pinned QEMU Kubernetes image-classification case."""

from __future__ import annotations

import json
import hashlib
import math
import re
import shlex
import statistics
import subprocess
import time
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from uuid import UUID

import numpy as np

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import verified_image_ref
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks import kernel_resources
from modules.benchmarks.execution import (
    BenchmarkExecution, BenchmarkFailure, capture as _capture, publish_completion,
    docker_image_matches, owned_docker_container_matches,
)
from modules.software.kubernetes.runtime_assets import check_cri_image
from modules.software.kubeedge.runtime import preflight as kubeedge_preflight
from modules.benchmarks.image_classification import resources as resource_policy
from modules.benchmarks.image_classification.measurements import (
    extract as extract_measurements, log_time, publisher_fields,
)
from modules.runtime_dispatch import BenchmarkRuntime
from resource_manager.owned_plan import ModuleInvocation


_READINESS = 300
_COMMAND = 30
_CONTAINER = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SUBSCRIBER = "subscriber"


@dataclass(frozen=True)
class _Scope:
    owner: str
    controller: object
    worker: object
    endpoints: tuple
    options: dict
    images: dict
    kernel_cohort: bool = False


def _planned_groups(experiment, plan, *, procedure_id="image_classification"):
    benchmark = experiment.benchmark
    if (
        benchmark is None or benchmark.descriptor.name != procedure_id
        or "benchmark" not in plan.targets or plan.targets != experiment.run.targets
    ):
        raise ValueError("Expected the selected image-classification benchmark")
    phase, = (phase for phase in plan.phases if phase.phase == "benchmark")
    entry, = phase.actions
    if (
        entry.owner.kind != ModuleKind.BENCHMARK or entry.owner.id != benchmark.id
        or entry.owner_type != benchmark.descriptor.name
        or not isinstance(entry.action, ModuleInvocation)
        or entry.action.participant_capability != "capability.endpoint_runtime"
    ):
        raise ValueError("Expected one exact owned classification invocation")

    resources = {vm.vm_id: vm for vm in experiment.infrastructure.resources}
    controllers = {vm.vm_id for vm in resources.values()
                   if vm.tier == "cloud" and vm.tags.get("role") == "controller"}
    edges = {vm.vm_id for vm in resources.values() if vm.tier == "edge"}
    workers = {vm.vm_id for vm in resources.values()
               if vm.tier == ("edge" if edges else "cloud")
               and vm.tags.get("role") == "worker"}
    endpoints = {vm.vm_id for vm in resources.values() if vm.tier == "endpoint"}
    if edges and not ((len(edges) == 1 and 1 <= len(endpoints) <= 8)
                      or (len(edges), len(endpoints)) in ((2, 2), (10, 20), (10, 40))):
        raise ValueError('First classification slice for KubeEdge requires one edge with '
                         'one through eight endpoints, two edge/endpoint pairs, or ten edges '
                         'with twenty or forty endpoints')
    if edges and (experiment.provider.config.get('guest_release') != '22.04'
                  or plan.targets != ('infrastructure', 'software', 'benchmark')
                  or experiment.run.required_prior_phase is not None):
        raise ValueError('First classification slice for KubeEdge requires a fresh '
                         'Jammy deployment')
    if len(workers) == 1 and not 1 <= len(endpoints) <= 8:
        raise ValueError("First classification slice requires one controller, one worker "
                         "and one through eight endpoints")
    if (len(experiment.infrastructure.resources) != 1 + len(workers) + len(endpoints)
        or len(controllers) != 1 or not 1 <= len(workers) <= 10
        or not 1 <= len(endpoints) <= 40 or len(endpoints) % len(workers)
        or not 1 <= len(endpoints) // len(workers) <= 8):
        raise ValueError('First classification slice requires one controller, one through ten '
                         'workers and equal groups of one through eight endpoints (at most forty)')
    assignments = {module.descriptor.name: set(module.assigned_vm_ids)
                   for module in experiment.software}
    orchestrator_type = "kubeedge" if edges else "kubernetes"
    if (len(experiment.software) != 2
        or assignments != {orchestrator_type: controllers | workers,
                           "endpoint_runtime": endpoints}):
        raise ValueError("First classification slice requires exact stock software assignments")
    software, = (phase for phase in plan.phases if phase.phase == "software")
    if len(software.images) != (13 if edges else 9):
        raise ValueError("First classification slice requires exact stock and Flannel image pins")
    kubernetes, = (module for module in experiment.software
                   if module.descriptor.name == orchestrator_type)
    if edges:
        kubeedge_preflight(experiment, plan, kubernetes, tuple(
            action for action in software.actions if action.owner.id == kubernetes.id))
    controller_id, = (vm_id for vm_id in kubernetes.assigned_vm_ids
                      if resources[vm_id].tags.get("role") == "controller")
    owner = f"benchmark.stage:{benchmark.id}"
    declarations = {image.role: image for image in phase.images}
    if len(phase.images) != 2 or set(declarations) != {"publisher", "subscriber"}:
        raise ValueError("Expected exactly the pinned subscriber and publisher roles")
    worker_ids = declarations["subscriber"].target_vm_ids
    endpoint_ids = declarations["publisher"].target_vm_ids
    assigned = set(benchmark.assigned_vm_ids)
    if not workers <= assigned <= controllers | workers:
        raise ValueError("Select all workers for classification. The controller is optional.")
    if worker_ids != tuple(sorted(workers)):
        raise ValueError("Subscriber targets must match the exact Kubernetes worker set")
    if endpoint_ids != tuple(sorted(endpoints)):
        raise ValueError("Publisher targets must match all endpoint participants")
    if set(entry.action.vm_ids) != assigned | endpoints:
        raise ValueError("Classification must invoke only the assigned VMs and all endpoints")
    pins = benchmark.config["image_pins"]
    for role, declaration in declarations.items():
        if (
            declaration.owner != owner or declaration.platform != "linux/amd64"
            or declaration.source_ref != pins[role]["source_ref"]
            or declaration.expected_config_digest != pins[role]["config_digest"]
        ):
            raise ValueError(f"Classification {role} declaration differs from its resolved inputs")
    providers = {module.id: module for module in experiment.software}
    binding, = (
        binding for binding in experiment.capability_bindings
        if binding.consumer == entry.owner
        and binding.capability == "capability.endpoint_runtime"
    )
    covered = {
        vm_id for provider in binding.providers
        if provider.kind == ModuleKind.SOFTWARE and provider.id in providers
        and "capability.endpoint_runtime" in providers[provider.id].descriptor.provides
        for vm_id in providers[provider.id].assigned_vm_ids
    }
    if not endpoints <= covered:
        raise ValueError("Classification endpoint capability does not cover its planned participants")
    options = {key: value for key, value in benchmark.config.items() if key != "image_pins"}
    resource_policy.allocations(options)
    if options["applications_per_worker"] != 1:
        raise ValueError("First classification slice requires one subscriber on the worker")
    per_worker = len(endpoint_ids) // len(worker_ids)
    groups = tuple((vm_id, endpoint_ids[index * per_worker:(index + 1) * per_worker])
                   for index, vm_id in enumerate(worker_ids))
    return owner, controller_id, groups, declarations, options


def _planned_scope(experiment, plan, *, procedure_id="image_classification"):
    owner, controller, groups, declarations, options = _planned_groups(
        experiment, plan, procedure_id=procedure_id)
    if len(groups) != 1:
        raise ValueError('Expected one exact Kubernetes worker in the single-worker procedure')
    worker, endpoints = groups[0]
    return owner, controller, worker, endpoints, declarations, options


def preflight(prepared):
    """Check classification scope, capabilities and pins before any runtime effects."""
    benchmark = prepared.experiment.benchmark
    if benchmark is not None and "image_pins" not in benchmark.config:
        raise ValueError("Set benchmark.config.image_pins to combined for one local endpoint "
                         "or use publisher and subscriber for MQTT classification")
    if _local_intent(prepared.experiment):
        from modules.benchmarks.image_classification import local_runtime  # pylint: disable=import-outside-toplevel
        local_runtime.planned_scope(prepared.experiment, prepared.plan)
        return None
    if _endpoint_intent(prepared.experiment):
        # Load the optional sibling only at the dispatch boundary to avoid a module cycle.
        from modules.benchmarks.image_classification import paired_runtime  # pylint: disable=import-outside-toplevel
        paired_runtime.planned_pairs(prepared.experiment, prepared.plan)
        return None
    _planned_groups(prepared.experiment, prepared.plan)
    return None


def _scope(experiment, plan, deployment, staged, forwards):
    owner, controller_id, worker_id, endpoint_ids, declarations, options = _planned_scope(
        experiment, plan,
    )
    guests, images = _bound_images(experiment, plan, deployment, staged, forwards,
                                  owner, declarations)
    return _Scope(
        owner, guests[controller_id], guests[worker_id],
        tuple(guests[vm_id] for vm_id in endpoint_ids), options, images,
        experiment.provider.config.get('guest_release', '20.04') == '22.04',
    )


def _local_intent(experiment):
    return (experiment is not None and experiment.benchmark is not None
            and "combined" in experiment.benchmark.config.get("image_pins", {}))


def _endpoint_intent(experiment):
    """Route any endpoint assignment to the finite paired admission, including invalid mixes."""
    if experiment is None or experiment.benchmark is None:
        return False
    assigned = set(experiment.benchmark.assigned_vm_ids) if experiment.benchmark else set()
    return any(vm.vm_id in assigned and vm.tier == "endpoint"
               for vm in experiment.infrastructure.resources)


def _distributed_intent(experiment):
    return experiment is not None and sum(
        vm.tier in {'cloud', 'edge'} and vm.tags.get('role') == 'worker'
        for vm in experiment.infrastructure.resources) > 1


def _bound_images(experiment, plan, deployment, staged, forwards, owner, declarations,
                  *, expected_platform="linux/amd64"):
    """Bind exact admitted guests, forwarded consumers and verified staged images."""
    resources = {vm.vm_id: vm for vm in experiment.infrastructure.resources}
    guests = {guest.vm_id: guest for guest in deployment.bindings}
    if len(guests) != len(deployment.bindings) or set(guests) != set(resources):
        raise ValueError("Expected exact admitted benchmark guest identities")
    if len({guest.ip for guest in guests.values()}) != len(guests):
        raise ValueError("Expected unique admitted benchmark guest addresses")
    phase, = (phase for phase in plan.phases if phase.phase == "benchmark")
    forwarded = {guest.vm_id: guest for guest in forwards.guests}
    consumers = {vm_id for declaration in declarations.values()
                 for vm_id in declaration.target_vm_ids}
    staged_targets = {
        vm_id for image in staged for declaration in plan.image_declarations
        if (declaration.owner, declaration.role) in image.bindings
        and image.local_name == declaration.local_name
        and image.identity.manifest_digest == declaration.source_manifest_digest
        and image.identity.config_digest == declaration.expected_config_digest
        and image.identity.platform == declaration.platform
        and image.immutable_ref == (
            forwards.registry.guest_authority + "/"
            + forwards.registry.destination(declaration).partition(":")[0]
            + f"@{declaration.source_manifest_digest}"
        )
        for vm_id in declaration.target_vm_ids
    }
    if (len(forwarded) != len(forwards.guests)
        or any(guests.get(vm_id) != guest for vm_id, guest in forwarded.items())
        or not consumers <= set(forwarded) <= staged_targets):
        raise ValueError("Verified forwards do not cover the exact admitted benchmark consumers")
    refs = {image.local_name: image.immutable_ref for image in staged}
    images = {}
    for role, declaration in declarations.items():
        matches = [image for image in staged if (owner, role) in image.bindings]
        ref = verified_image_ref(
            phase.images, refs, forwards.registry.guest_authority, owner, role,
            mapped_repository=forwards.registry.destination(declaration),
        )
        if len(matches) != 1:
            raise ValueError(f"Missing or duplicate staged {role} identity")
        image = matches[0]
        if (
            declaration.owner != owner or image.immutable_ref != ref
            or image.identity.manifest_digest != declaration.source_manifest_digest
            or image.identity.config_digest != declaration.expected_config_digest
            or (declaration.platform, image.identity.platform)
            != (expected_platform, expected_platform)
        ):
            raise ValueError(f"Unexpected staged {role} identity")
        images[role] = (declaration, image)
    for vm_id in resources:
        guest = guests[vm_id]
        if str(IPv4Address(guest.ip)) != guest.ip or not _NAME.fullmatch(_hostname(guest)):
            raise ValueError(f"Invalid admitted benchmark identity for VM {vm_id}")
    return guests, images


def _hostname(guest):
    return guest.name.replace("_", "")


def _job(name, labels, worker, reference, options, endpoint_count):
    cpu = options["application_worker_cpu"]
    allocation = resource_policy.allocations(options)["subscriber"]
    limits = {"cpu": allocation["cpu_quantity"], "memory": str(allocation["memory_bytes"])}
    return {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": name, "namespace": "default", "labels": labels},
        "spec": {
            "parallelism": 1, "completions": 1, "backoffLimit": 0,
            "activeDeadlineSeconds": _READINESS + options["duration"] + 180,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "nodeName": worker, "restartPolicy": "Never",
                    "containers": [{
                        "name": _SUBSCRIBER, "image": reference, "imagePullPolicy": "Always",
                        "resources": {"requests": dict(limits), "limits": dict(limits)},
                        "env": [
                            {"name": "MQTT_LOCAL_IP", "valueFrom": {
                                "fieldRef": {"fieldPath": "status.hostIP"},
                            }},
                            {"name": "MQTT_LOGS", "value": "True"},
                            {"name": "CPU_THREADS", "value": str(max(1, int(cpu)))},
                            {"name": "ENDPOINT_CONNECTED", "value": str(endpoint_count)},
                        ],
                    }],
                },
            },
        },
    }


def _uid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _delete_options(uid):
    return {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
            "preconditions": {"uid": uid}}


def _matches_labels(metadata, labels):
    actual = metadata.get("labels", {})
    return all(actual.get(key) == value for key, value in labels.items())


def _owned_pod(pod, job_uid, labels, worker, reference):
    metadata = pod["metadata"]
    refs = metadata.get("ownerReferences", [])
    spec = pod["spec"]
    containers = spec["containers"]
    if (
        not _matches_labels(metadata, labels) or not _uid(metadata.get("uid"))
        or not _NAME.fullmatch(metadata.get("name", ""))
        or not any(ref.get("kind") == "Job" and ref.get("uid") == job_uid
                   and ref.get("controller") is True for ref in refs)
        or spec.get("nodeName") != worker or len(containers) != 1
        or containers[0].get("name") != _SUBSCRIBER or containers[0].get("image") != reference
    ):
        raise ValueError("Subscriber Pod does not match the owned Job, placement and image")
    return pod


def _cri_streams(raw):
    streams = {"stdout": bytearray(), "stderr": bytearray()}
    pending = {}
    lines = []
    if raw and not raw.endswith(b"\n"):
        raise ValueError("Incomplete CRI log record")
    for record in raw.split(b"\n")[:-1]:
        stamp, stream, flag, payload = record.split(b" ", 3)
        stream = stream.decode("ascii")
        if stream not in streams or flag not in (b"P", b"F"):
            raise ValueError("Invalid CRI log stream or record flag")
        start, fragments = pending.setdefault(stream, (stamp, bytearray()))
        fragments.extend(payload)
        if flag == b"F":
            streams[stream].extend(fragments + b"\n")
            if stream == "stdout":
                lines.append((start + b" " + fragments).decode("utf-8"))
            del pending[stream]
    if pending:
        raise ValueError("Incomplete CRI partial log record")
    return {name: bytes(contents) for name, contents in streams.items()}, lines


def _summary(lines, marker, expected):
    values = [int(match.group(1)) for line in lines if (match := re.search(marker, line))]
    if values != [expected]:
        raise ValueError("Missing, ambiguous or incorrect completion summary")


def _finite(values):
    if not values or not all(math.isfinite(value) for value in values.values()):
        raise ValueError("Missing finite benchmark metrics")
    return {key: float(value) for key, value in values.items()}


def _percentile(values):
    values = sorted(values)
    result = values[int(len(values) * 0.05):int(len(values) * 0.90)]
    if not result:
        raise ValueError("Missing percentile observations")
    return result


def _publisher_metrics(lines, expected):
    fields = [field for line in lines for field in publisher_fields(line)]
    samples = {
        name: [number for metric, unit, number in fields
               if metric == label and unit == units and number >= 0]
        for name, label, units in (
            ("sent", "Sending data", "bytes"), ("received", "Latency", "ns"),
            ("preparation", "Preparation and preprocessing", "ns"),
        )
    }
    if len(samples["sent"]) != expected or len(samples["received"]) != expected:
        raise ValueError("Publisher per-image send or return count differs from the plan")
    preparation_records = sum(line.count("Preparation and preprocessing") for line in lines)
    if len(samples["preparation"]) != expected or preparation_records != expected:
        raise ValueError("Publisher per-image preparation measurements differ from the plan")
    _summary(lines, r"Finished, sent ([0-9]+) images\s*$", expected)
    _summary(lines, r"All ([0-9]+) images have been received back\s*$", expected)
    latency = _percentile(samples["received"])
    return len(samples["preparation"]), _finite({
        "total_time": (log_time(lines[-1]) - log_time(lines[0])).total_seconds(),
        "proc_avg": statistics.mean(_percentile(samples["preparation"])) / 1e6,
        "data_avg": statistics.mean(samples["sent"]) / 1e3,
        "latency_avg": statistics.mean(latency) / 1e6,
        "latency_stdev": statistics.pstdev(latency) / 1e6,
    })


def _worker_metrics(worker, processing, delays):
    start = next((line for line in worker if "Read image and apply ML" in line), None)
    end = next((line for line in reversed(worker) if "Get item" in line), None)
    if start is None or end is None:
        raise ValueError("Missing subscriber timing markers")
    metrics = {
        "subscriber.total_time": round((log_time(end) - log_time(start)).total_seconds(), 2),
        "subscriber.proc_avg": round(np.mean(_percentile(processing)), 2),
    }
    # The historical trim is empty for zero or one nonnegative observation.
    if len(delays) >= 2:
        retained = _percentile(delays)
        metrics["subscriber.comm_delay_avg"] = round(np.mean(retained), 2)
        metrics["subscriber.comm_delay_stdev"] = round(np.std(retained), 2)
    return metrics


def _metrics(worker, publishers, expected):
    total = expected * len(publishers)
    processing = [round(int(match[1]) / 10**6, 4) for line in worker
                  if (match := re.search(r"Processing \(ns\):\s*([0-9]+)\s*$", line))]
    if len(processing) != total:
        raise ValueError("Subscriber per-image processed count differs from the plan")
    one_way = [int(match.group(1)) for line in worker
               if (match := re.search(r"\bLatency \(ns\):\s*([+-]?[0-9]+)\s*$", line))]
    if len(one_way) != total or sum(line.count("Latency") for line in worker) != total:
        raise ValueError("Subscriber per-image one-way measurements differ from the plan")
    delays = [round(sample / 10**6, 4) for sample in one_way if sample >= 0]
    _summary(worker, r"Finished, processed images: ([0-9]+)\s*$", total)
    counts = {
        "subscriber.processed": total,
        "subscriber.one_way_valid": len(delays),
        "subscriber.one_way_clock_skew_excluded": total - len(delays),
    }
    metrics = _worker_metrics(worker, processing, delays)
    for vm_id, lines in sorted(publishers.items()):
        preparation_samples, values = _publisher_metrics(lines, expected)
        prefix = f"publisher.{vm_id}"
        counts.update({
            f"{prefix}.sent": expected, f"{prefix}.received": expected,
            f"{prefix}.preparation_samples": preparation_samples,
        })
        metrics.update({f"{prefix}.{key}": value for key, value in values.items()})
    return counts, _finite(metrics)


def _kernel_identity(record, cri):
    """Stable native fields bracket a point; counters and timestamps may change."""
    if cri:
        status = record['status']
        return (status['id'], status['metadata'], status['labels'], status['imageRef'],
                status['logPath'], record['info']['pid'])
    return (record['Id'], record['Name'], record['Image'], record['Config']['Image'],
            record['Config']['Labels'], record['State']['Pid'], record['State']['Running'])


@dataclass
class _Publisher:
    guest: object
    name: str
    image_id: str | None = None
    container_id: str | None = None
    attempted: bool = False
    verified: bool = False


@dataclass
class _Run:
    procedure_id = 'image_classification'
    name_prefix = 'classification'
    benchmark_label = 'image-classification'
    directory: Path
    scope: _Scope
    deployment: object
    forwards: object
    token: str
    artifacts: dict = field(default_factory=dict)
    images: list = field(default_factory=list)
    placements: list = field(default_factory=list)
    publishers: tuple = ()
    job_uid: str | None = None
    job_attempted: bool = False
    pod: dict | None = None
    cri_id: str | None = None
    cri_log_path: str | None = None
    kernel_samples: dict = field(default_factory=dict)
    artifact_prefix: str = ''
    completion_deadline: float | None = None

    @property
    def job_name(self):
        suffix = f'-{self.scope.worker.vm_id}' if self.artifact_prefix else ''
        return f"{self.name_prefix}-{self.token}{suffix}"

    @property
    def labels(self):
        labels = {"continuum.io/run": self.token, "continuum.io/benchmark": self.benchmark_label}
        if self.artifact_prefix:
            labels['continuum.io/worker-vm-id'] = str(self.scope.worker.vm_id)
        return labels

    @property
    def expected_count(self):
        """Keep the procedure's finite published pacing separate from resource policy."""
        return self.scope.options['duration'] * self.scope.options['frequency']

    @property
    def cpu_threads(self):
        """Classification retains its existing per-CPU processing child count."""
        return max(1, int(self.scope.options['application_worker_cpu']))

    def publisher_name(self, guest):
        """Bind names to the same owned procedure as the Job and labels."""
        return f'{self.name_prefix}-{self.token}-{guest.vm_id}'

    def requested_resources(self):
        """Preserve the existing classification resource receipt by default."""
        return resource_policy.requested_record(self.scope.options)

    def measurement_demand(self):
        """Configured demand remains separate from observed offer or completion rate."""
        return {
            'frequency_hz_per_publisher': self.scope.options['frequency'],
            'duration_seconds': self.scope.options['duration'],
            'publisher_count': len(self.scope.endpoints),
            'kind': 'configured_nominal_demand_not_observed_offer_rate',
        }

    def completion_metrics(self, worker_lines, publisher_lines):
        """Validate this procedure's summaries and finite observations."""
        return _metrics(worker_lines, publisher_lines, self.expected_count)

    def save(self, role, data):
        parent = f'benchmark/{self.artifact_prefix}' if self.artifact_prefix else 'benchmark'
        path = f'{parent}/{role}'
        with (self.directory / path).open("xb") as stream:
            stream.write(data)
        self.artifacts[role] = path

    def measurements(self):
        """Bind available marginal samples only to admitted native observations."""
        expected = self.expected_count
        counts = {"subscriber": expected * len(self.scope.endpoints),
                  **{f"publisher.{guest.vm_id}": expected for guest in self.scope.endpoints}}
        samples, metadata, optional = extract_measurements(
            self.measurement_components(), counts, configured_demand=self.measurement_demand(),
            procedure_id=self.procedure_id)
        self.save("samples.csv", samples)
        self.save("measurement.json", canonical_json(metadata) + b"\n")
        return optional

    def measurement_components(self):
        """Expose only admitted native streams for single or grouped extraction."""
        components = []
        targets = [("subscriber", self.scope.worker, self.cri_id, "subscriber.cri", "cri")]
        targets.extend(("publisher", publisher.guest, publisher.container_id,
                        f"publisher.{publisher.guest.vm_id}.stdout", "docker")
                       for publisher in self.publishers if publisher.verified)
        for role, guest, cid, artifact, native_format in targets:
            images = [image for image in self.images
                      if image["role"] == role and image["vm_id"] == guest.vm_id]
            if cid is None or len(images) != 1 or artifact not in self.artifacts:
                continue
            components.append({
                "role": role, "vm_id": guest.vm_id, "container_id": cid, "image": images[0],
                "artifact": self.artifacts[artifact], "format": native_format,
                "raw": (self.directory / self.artifacts[artifact]).read_bytes(),
            })
        return components

    def command(self, guest, arguments, *, payload=None, timeout=_COMMAND, logs=None):
        key = str(self.deployment.ssh_key)
        command = [
            "/usr/bin/ssh", *scoped_ssh_options(self.deployment.known_hosts), "-T", "-i", key,
            "--", f"{guest_login_name(guest.name)}@{guest.ip}", shlex.join(arguments),
        ]
        try:
            status, output, error = _capture(command, payload, timeout)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self.diagnostic(guest, arguments, None, str(exc).encode())
            raise
        self.diagnostic(guest, arguments, status, error)
        if logs is not None:
            for name, data in (("stdout", output), ("stderr", error)):
                role = f"{logs}.{name}"
                if role not in self.artifacts:
                    self.save(role, data)
        if status:
            raise RuntimeError(f"VM {guest.vm_id}: {' '.join(arguments[:3])} exited {status}")
        return output

    def diagnostic(self, guest, arguments, status, error):
        parent = f'benchmark/{self.artifact_prefix}' if self.artifact_prefix else 'benchmark'
        path = f'{parent}/commands.jsonl'
        with (self.directory / path).open("ab") as stream:
            stream.write(canonical_json({
                "vm_id": guest.vm_id, "command": list(arguments[:3]),
                "exit_status": status, "stderr_excerpt": error[:4096].decode(errors="replace"),
            }) + b"\n")
        self.artifacts["commands.jsonl"] = path

    def kube(self, *arguments, payload=None):
        return self.command(
            self.scope.controller, ("kubectl", "--namespace=default", "--request-timeout=10s",
                                    *arguments), payload=payload,
        )

    def get_job(self):
        raw = self.kube("get", "job", self.job_name, "--ignore-not-found", "-o", "json")
        if not raw.strip():
            return None
        job = json.loads(raw)
        self.check_job(job)
        return job

    def check_job(self, job):
        metadata = job["metadata"]
        expected = self.job["spec"]["template"]["spec"]
        actual = job["spec"]["template"]["spec"]
        if (
            metadata.get("name") != self.job_name or not _uid(metadata.get("uid"))
            or not _matches_labels(metadata, self.labels)
            or self.job_uid not in (None, metadata["uid"])
            or actual.get("nodeName") != expected["nodeName"]
            or [item.get("image") for item in actual["containers"]]
            != [item["image"] for item in expected["containers"]]
        ):
            raise ValueError("Refusing Job whose exact identity and owned scope could not be proved")

    @property
    def job(self):
        return _job(
            self.job_name, self.labels, _hostname(self.scope.worker),
            self.scope.images["subscriber"][1].immutable_ref, self.scope.options,
            len(self.scope.endpoints),
        )

    def pods(self):
        selector = ",".join(f"{key}={value}" for key, value in sorted(self.labels.items()))
        return json.loads(self.kube("get", "pods", "-l", selector, "-o", "json"))["items"]

    def current_pod(self):
        pods = self.pods()
        if not pods:
            return None
        pod, = pods
        _owned_pod(
            pod, self.job_uid, self.labels, _hostname(self.scope.worker),
            self.scope.images["subscriber"][1].immutable_ref,
        )
        if self.pod is not None and self.pod["metadata"]["uid"] != pod["metadata"]["uid"]:
            raise ValueError("Owned subscriber Pod identity changed")
        self.pod = pod
        return pod

    def observe(self, role, guest, image_id):
        declaration, staged = self.scope.images[role]
        self.images.append({
            "role": role, "vm_id": guest.vm_id, "source_ref": declaration.source_ref,
            "staged_ref": staged.immutable_ref, "manifest_digest": staged.identity.manifest_digest,
            "config_digest": staged.identity.config_digest, "observed_image_id": image_id,
        })
        self.placements.append({
            "role": role, "vm_id": guest.vm_id, "guest_name": guest.name,
            "runtime_node": _hostname(guest),
        })

    def check_job_resources(self, job):
        """Allocation policy must not participate in ownership admission or cleanup."""
        resource_policy.check_pod_resources(
            job["spec"]["template"]["spec"]["containers"][0].get("resources", {}),
            resource_policy.allocations(self.scope.options)["subscriber"],
        )

    def resource_observation(self, role, guest, cid, record, checker, *, native_role,
                             job_uid=None, pod_uid=None):
        """Keep native policy and partial failure evidence only after identity admission."""
        allocation = resource_policy.allocations(self.scope.options)[
            "subscriber" if role == "subscriber" else "publisher"
        ]
        binding = {
            "vm_id": guest.vm_id, "guest_name": guest.name, "guest_ip": guest.ip,
            "guest_uuid": guest.uuid, "container_id": cid,
            "image": self.scope.images["subscriber" if role == "subscriber" else "publisher"]
                     [1].immutable_ref,
        }
        if job_uid is not None:
            binding.update(job_uid=job_uid, pod_uid=pod_uid)
        failure = None
        observed = None
        try:
            observed = checker(record, allocation)
        except ValueError as exc:
            failure = exc
        name = f"{role}.resources.json"
        # Preserve the first observation. A later changed policy gets distinct
        # evidence rather than replacing the successful admission snapshot.
        if failure is not None and name in self.artifacts:
            name = f"{role}.resources.failed.json"
            native_role = f"{role}.resources.failed.inspect.json"
        if name not in self.artifacts:
            if native_role not in self.artifacts:
                self.save(native_role, canonical_json(record) + b"\n")
            self.save(name, canonical_json({
                "kind": "ContinuumClassificationRuntimeResources", "schema_version": 1,
                "binding": binding, "requested": allocation, "observed": observed,
                "native_artifact": self.artifacts[native_role],
                "runtime_configuration_verified": failure is None,
                "detail": str(failure) if failure else None,
                "kernel_cgroup_limits": "not_observed",
            }) + b"\n")
        if failure is not None:
            raise failure

    def sample_kernel(self, role, guest, cid, before_raw, *, pod_uid=None):
        """Observe one admitted running process; preserve partial reads before failure."""
        if not getattr(self.scope, 'kernel_cohort', False) or role in self.kernel_samples:
            return
        cri = role == 'subscriber'
        sample = {'status': 'failed', 'vm_id': guest.vm_id, 'guest_uuid': guest.uuid,
                  'before_raw': before_raw.decode('utf-8')}
        self.kernel_samples[role] = sample
        try:
            before = json.loads(before_raw)
            pid = before['info']['pid'] if cri else before['State']['Pid']
            request = {'pid': pid, 'container_id': cid, 'runtime': 'cri' if cri else 'docker',
                       'pod_uid': pod_uid}
            sample['request'] = request
            if _kernel_identity(before, cri)[0] != cid:
                raise ValueError('Native container identity differs before kernel observation')
            if not cri and before['State'].get('OOMKilled') is not False:
                raise ValueError('Native publisher OOM state is missing or reports a kill')
            allocation = resource_policy.allocations(self.scope.options)[
                'subscriber' if cri else 'publisher']
            arguments = kernel_resources.arguments(request)
            raw = self.command(guest, arguments)
            sample.update(collector_argv=list(arguments), collector_raw=raw.decode('utf-8'))
            proof = kernel_resources.verify(json.loads(raw), request, allocation)
            sample['proof'] = proof
            if proof['status'] != 'matches' or proof['usage']['memory_events']['oom_kill'] != 0:
                raise ValueError('Kernel policy is restricted or reports OOM kills')
            arguments = (('sudo', '-n', 'crictl', 'inspect', '-o', 'json', cid) if cri else
                         ('docker', 'container', 'inspect', cid))
            raw = self.command(guest, arguments)
            sample['after_raw'] = raw.decode('utf-8')
            after = json.loads(raw)
            if not cri:
                after, = after
                state = after['State']
                if state.get('OOMKilled') is not False:
                    raise ValueError('Native publisher OOM state is missing or reports a kill')
                if (state.get('Running') is False and
                    (type(state.get('ExitCode')) is not int or state['ExitCode'] != 0)):
                    raise ValueError('Native publisher reports an unsuccessful exit')
            first, last = _kernel_identity(before, cri), _kernel_identity(after, cri)
            if first != last:
                state = after.get('State', {})
                if (not cri and first[:-2] == last[:-2] and state.get('Running') is False
                    and state.get('Status') == 'exited' and type(state.get('Pid')) is int
                    and state['Pid'] == 0):
                    sample.update(status='unobserved',
                                  detail='Admitted publisher exited before the final identity read')
                    return
                raise ValueError('Native container identity changed around kernel observation')
            sample['status'] = 'observed'
        except kernel_resources.ProcessDisappeared as error:
            sample.update(status='unobserved', detail=str(error))
        except BaseException as error:
            sample['detail'] = str(error) or type(error).__name__
            raise

    def kernel_summary(self):
        """Coverage is explicit even when an early failure prevents a live observation."""
        enabled = getattr(self.scope, 'kernel_cohort', False)
        expected = (('subscriber', self.scope.worker),
                    *((f'publisher.{guest.vm_id}', guest) for guest in self.scope.endpoints))
        samples = {role: self.kernel_samples.get(role, {
            'status': 'unobserved' if enabled else 'unsupported_cohort',
            'vm_id': guest.vm_id, 'guest_uuid': guest.uuid,
            'detail': 'No admitted running process sampled' if enabled else
                      'Kernel observation is qualified only for explicit Jammy guests',
        }) for role, guest in expected}
        return {'kind': 'ContinuumClassificationKernelSamples', 'schema_version': 1,
                'status': 'complete' if all(row['status'] == 'observed'
                                           for row in samples.values()) else 'incomplete',
                'samples': samples,
                'limits': 'Point observations in the guest; shared ancestors are not exclusive '
                          'capacity; no continuous usage, peak or physical-host cap claim'}

    def runtime_versions(self):
        """Retain native version responses for the producer-specific inspect formats."""
        worker = self.scope.worker
        native = "subscriber.runtime-version.txt"
        raw = self.command(worker, ("sudo", "-n", "crictl", "version"))
        self.save(native, raw)
        version = {}
        for line in raw.decode("utf-8").splitlines():
            key, separator, value = line.partition(":")
            if not separator or key in version or not value.strip():
                raise ValueError("resources: invalid native crictl runtime version response")
            version[key] = value.strip()
        if (set(version) != {"Version", "RuntimeName", "RuntimeVersion", "RuntimeApiVersion"}
            or version["RuntimeName"] != "containerd"):
            raise ValueError("resources: expected the native containerd runtime version response")
        client_native = "subscriber.crictl-version.txt"
        client = self.command(worker, ("crictl", "--version"))
        self.save(client_native, client)
        versions = [{"role": "subscriber", "vm_id": worker.vm_id,
                     "native_artifact": self.artifacts[native], "version": version,
                     "client_native_artifact": self.artifacts[client_native],
                     "client_version": client.decode("utf-8").strip()}]
        for publisher in self.publishers:
            native = f"publisher.{publisher.guest.vm_id}.runtime-version.json"
            raw = self.docker(publisher, "version", "--format={{json .}}")
            self.save(native, raw)
            versions.append({"role": "publisher", "vm_id": publisher.guest.vm_id,
                             "native_artifact": self.artifacts[native],
                             "version": json.loads(raw)})
        self.save("resources.runtime.json", canonical_json({
            "kind": "ContinuumClassificationResourceRuntimes", "schema_version": 1,
            "versions": versions, "evidence_scope": "runtime_configuration",
            "kernel_cgroup_limits": "not_observed",
        }) + b"\n")

    def prepare(self):
        self.forwards.assert_live()
        self.runtime_versions()
        nodes = json.loads(self.kube("get", "nodes", "-o", "json"))["items"]
        for guest in (self.scope.controller, self.scope.worker):
            node, = (node for node in nodes if node["metadata"]["name"] == _hostname(guest))
            status = node["status"]
            addresses = [item["address"] for item in status["addresses"]
                         if item["type"] == "InternalIP"]
            if addresses != [guest.ip] or not any(
                item["type"] == "Ready" and item["status"] == "True"
                for item in status["conditions"]
            ):
                raise ValueError(f"Admitted VM {guest.vm_id} is not the expected Ready node")
        probe = ("python3", "-c",
                 "import socket,sys; socket.create_connection((sys.argv[1],1883),4).close()")
        for endpoint in self.scope.endpoints:
            self.command(endpoint, (*probe, self.scope.worker.ip))
            self.command(self.scope.worker, (*probe, endpoint.ip))
        request = self.job
        payload = canonical_json(request)
        self.job_attempted = True
        self.completion_deadline = time.monotonic() + request['spec']['activeDeadlineSeconds']
        job = json.loads(self.kube("create", "-f", "-", "-o", "json",
                                   payload=payload))
        self.check_job(job)
        self.job_uid = job["metadata"]["uid"]
        self.save("job.created.json", canonical_json(job))
        self.check_job_resources(job)

    def ready(self):
        deadline = time.monotonic() + _READINESS
        while time.monotonic() < deadline:
            self.forwards.assert_live()
            job = self.get_job()
            if job is None or job.get("status", {}).get("failed"):
                raise RuntimeError("Subscriber Job disappeared or failed before readiness")
            self.check_job_resources(job)
            if job.get("status", {}).get("succeeded"):
                raise RuntimeError("Subscriber Job completed before readiness")
            pod = self.current_pod()
            phase = pod["status"]["phase"] if pod is not None else None
            if pod is not None:
                resource_policy.check_pod_resources(
                    pod["spec"]["containers"][0].get("resources", {}),
                    resource_policy.allocations(self.scope.options)["subscriber"],
                )
                if phase in {"Succeeded", "Failed"}:
                    raise RuntimeError(f"Subscriber Pod reached {phase} before readiness")
            if phase == "Running":
                statuses = pod["status"].get("containerStatuses", [])
                if len(statuses) == 1 and statuses[0].get("ready") is True:
                    if self.cri_id is None:
                        self.check_subscriber(statuses[0])
                    elif statuses[0].get("containerID") != f"containerd://{self.cri_id}":
                        raise ValueError("Ready subscriber container identity changed")
                    logs = self.kube("logs", pod["metadata"]["name"], "-c", _SUBSCRIBER)
                    threads = self.cpu_threads
                    if (b"Subscribed to topic" in logs
                        and len(set(re.findall(rb"\[(ForkPoolWorker-[0-9]+)\] Preparations finished",
                                               logs))) >= threads):
                        return
            time.sleep(1)
        raise TimeoutError("Subscriber broker subscription or model readiness timed out")

    def check_subscriber(self, status):
        prefix, _, cid = status.get("containerID", "").partition("://")
        if (status.get("name") != _SUBSCRIBER or prefix != "containerd"
            or not _CONTAINER.fullmatch(cid) or status.get("restartCount") != 0):
            raise ValueError("Expected one exact unrestarted subscriber CRI container")
        worker = self.scope.worker
        _, image = self.scope.images["subscriber"]
        raw = self.command(worker, ("sudo", "-n", "crictl", "inspect", "-o", "json", cid))
        self.save("subscriber.inspect.json", raw)
        record = json.loads(raw)
        inspected = record["status"]
        meta = self.pod["metadata"]
        path = f"/var/log/pods/default_{meta['name']}_{meta['uid']}/subscriber/0.log"
        if (inspected["id"] != cid or inspected["metadata"]["name"] != _SUBSCRIBER
            or inspected["labels"].get("io.kubernetes.pod.uid") != meta["uid"]
            or inspected["logPath"] != path
            or inspected["imageRef"] not in {image.identity.config_digest, image.immutable_ref}):
            raise ValueError("CRI subscriber identity does not match the owned Pod")
        self.cri_id, self.cri_log_path = cid, path
        self.resource_observation(
            "subscriber", worker, cid, record, resource_policy.cri_policy,
            native_role="subscriber.inspect.json", job_uid=self.job_uid, pod_uid=meta["uid"],
        )
        self.sample_kernel('subscriber', worker, cid, raw, pod_uid=meta['uid'])
        raw = self.command(
            worker, ("sudo", "-n", "crictl", "inspecti", "-o", "json", image.immutable_ref),
        )
        self.save("subscriber.image.json", raw)
        result = json.loads(raw)
        check_cri_image(result, image.immutable_ref, image.identity.config_digest)
        self.observe("subscriber", worker, result["status"]["id"])

    def docker(self, publisher, *args, **kwargs):
        return self.command(publisher.guest, ("docker", *args), **kwargs)

    def publisher_labels(self, publisher):
        return {**self.labels, "continuum.io/vm-id": str(publisher.guest.vm_id)}

    def inspect_publisher(self, publisher, *, policy=False):
        raw = self.docker(publisher, "container", "inspect", publisher.container_id)
        result, = json.loads(raw)
        _, image = self.scope.images["publisher"]
        if not owned_docker_container_matches(
            result, publisher.container_id, publisher.name, self.publisher_labels(publisher),
            image.immutable_ref, publisher.image_id,
        ):
            raise ValueError("Refusing publisher whose exact image and ownership differ")
        publisher.verified = True
        if policy:
            if self.artifact_prefix:
                expected = self.publisher_environment(publisher)
                observed = {key: [] for key in expected}
                for item in result['Config'].get('Env', []):
                    key, separator, value = item.partition('=')
                    if separator and key in observed:
                        observed[key].append(value)
                if observed != {key: [str(value)] for key, value in expected.items()}:
                    role = f'publisher.{publisher.guest.vm_id}.environment.failed.inspect.json'
                    if role not in self.artifacts:
                        self.save(role, raw)
                    raise ValueError('Publisher environment differs from its exact worker group')
            self.resource_observation(
                f"publisher.{publisher.guest.vm_id}", publisher.guest, publisher.container_id,
                result, resource_policy.docker_policy,
                native_role=f"publisher.{publisher.guest.vm_id}.resources.inspect.json",
            )
            if result.get('State', {}).get('Running') is True:
                self.sample_kernel(f'publisher.{publisher.guest.vm_id}', publisher.guest,
                                   publisher.container_id,
                                   canonical_json(result))
        return result

    def publisher_environment(self, publisher):
        """The group mapping controls the exact destination and finite workload operands."""
        return {'MQTT_LOCAL_IP': publisher.guest.ip, 'MQTT_REMOTE_IP': self.scope.worker.ip,
                'MQTT_LOGS': 'True', 'FREQUENCY': self.scope.options['frequency'],
                'DURATION': self.scope.options['duration']}

    def create_publishers(self):
        _, image = self.scope.images["publisher"]
        ref = image.immutable_ref
        options = self.scope.options
        allocation = resource_policy.allocations(options)["publisher"]
        for publisher in self.publishers:
            self.forwards.assert_live()
            self.docker(publisher, "image", "pull", "--platform=linux/amd64", ref, timeout=180)
            raw = self.docker(publisher, "image", "inspect", ref)
            result, = json.loads(raw)
            if not docker_image_matches(
                result, ref, image.identity.manifest_digest, image.identity.config_digest,
            ):
                raise ValueError("Publisher local image differs from the immutable staged image")
            publisher.image_id = result["Id"]
            self.save(f"publisher.{publisher.guest.vm_id}.image.json", raw)
            env = self.publisher_environment(publisher)
            flags = [f"--env={key}={value}" for key, value in env.items()]
            labels = [f"--label={key}={value}"
                      for key, value in self.publisher_labels(publisher).items()]
            publisher.attempted = True
            raw = self.docker(
                publisher, "container", "create", "--pull=never", "--platform=linux/amd64",
                "--network=host", f"--name={publisher.name}",
                f"--cpus={allocation['cpu_millicores'] // 1000}."
                f"{allocation['cpu_millicores'] % 1000:03d}",
                f"--memory={allocation['memory_bytes']}",
                *labels, *flags, ref,
            )
            cid = raw.decode("ascii").strip()
            if not _CONTAINER.fullmatch(cid):
                raise ValueError("Missing exact publisher container ID")
            publisher.container_id = cid
            self.inspect_publisher(publisher, policy=True)

    def execute(self):
        if self.completion_deadline is None:
            raise ValueError('Subscriber Job completion deadline is not initialized')
        if time.monotonic() >= self.completion_deadline:
            raise TimeoutError('Owned Job or publisher completion timed out')
        self.start_publishers()
        self.wait_complete(self.completion_deadline)

    def start_publishers(self):
        """Start without waiting so all admitted worker groups can overlap."""
        for publisher in self.publishers:
            self.inspect_publisher(publisher, policy=True)
            self.docker(publisher, "container", "start", publisher.container_id)
            result = self.inspect_publisher(publisher, policy=True)
            self.observe("publisher", publisher.guest, result["Image"])
    def wait_complete(self, deadline):
        """Wait under the caller's shared finite workload deadline."""
        while time.monotonic() < deadline:
            self.forwards.assert_live()
            job = self.get_job()
            if job is None:
                raise RuntimeError("Owned subscriber Job disappeared")
            self.check_job_resources(job)
            status = job.get("status", {})
            if status.get("failed"):
                raise RuntimeError("Owned subscriber Job failed")
            states = [self.inspect_publisher(publisher, policy=True)["State"]
                      for publisher in self.publishers]
            if any(state["Status"] in {"dead", "exited"} and state["ExitCode"] != 0
                   for state in states):
                raise RuntimeError("An owned publisher exited unsuccessfully")
            if (status.get("succeeded") == 1 and any(
                item["type"] == "Complete" and item["status"] == "True"
                for item in status.get("conditions", [])
            ) and all(state["Status"] == "exited" for state in states)):
                pod = self.current_pod()
                item, = pod["status"]["containerStatuses"]
                if (item["containerID"] != f"containerd://{self.cri_id}"
                    or item["state"]["terminated"]["exitCode"] != 0):
                    raise ValueError("Completed Pod did not run the verified subscriber")
                return
            time.sleep(1)
        raise TimeoutError("Owned Job or publisher completion timed out")

    def collect(self):
        errors = []
        self.save('kernel_resources.json', canonical_json(self.kernel_summary()) + b'\n')

        def capture(operation):
            try:
                operation()
            except Exception as exc:  # Independent captures preserve partial workload evidence.
                errors.append(str(exc))

        if self.job_attempted:
            def job_evidence():
                job = self.get_job()
                if job is not None:
                    self.job_uid = job["metadata"]["uid"]
                    self.save("job.final.json", canonical_json(job))
                    pod = self.current_pod()
                    if pod is not None:
                        self.save("pod.json", canonical_json(pod))
            capture(job_evidence)
        if self.cri_log_path is not None:
            def subscriber_logs():
                raw = self.command(self.scope.worker, ("sudo", "-n", "cat", "--", self.cri_log_path))
                self.save("subscriber.cri", raw)
                streams, _ = _cri_streams(raw)
                for stream, data in streams.items():
                    self.save(f"subscriber.{stream}", data)
            capture(subscriber_logs)
        for publisher in self.publishers:
            if publisher.container_id is not None:
                def publisher_logs(publisher=publisher):
                    prefix = f"publisher.{publisher.guest.vm_id}"
                    self.save(f"{prefix}.inspect.json",
                              canonical_json(self.inspect_publisher(publisher)))
                    self.docker(publisher, "container", "logs", "--timestamps",
                                publisher.container_id, logs=prefix)
                capture(publisher_logs)
        return errors

    def cleanup_publisher(self, publisher):
        if not publisher.attempted:
            return
        identity = publisher.container_id
        filter_arg = f"id={identity}" if identity else f"name=^/{publisher.name}$"
        query = ("container", "ls", "--all", "--no-trunc", f"--filter={filter_arg}",
                 "--format={{.ID}}")
        ids = self.docker(publisher, *query).decode("ascii").splitlines()
        if not ids:
            if not publisher.verified:
                raise RuntimeError(
                    f"Publisher {publisher.name} cleanup unverified after unconfirmed create"
                )
            return
        cid, = ids
        if not _CONTAINER.fullmatch(cid) or identity not in (None, cid):
            raise ValueError("Ambiguous publisher container cleanup identity")
        publisher.container_id = cid
        self.inspect_publisher(publisher)
        self.docker(publisher, "container", "rm", "-f", cid)
        if self.docker(publisher, *query).strip():
            raise RuntimeError("Owned publisher remains after removal")

    def cleanup_job(self):
        if not self.job_attempted:
            return
        job = self.get_job()
        if job is None and self.job_uid is None:
            raise RuntimeError(f"Job {self.job_name} cleanup unverified after unconfirmed create")
        if job is not None:
            self.job_uid = job["metadata"]["uid"]
            uri = f"/apis/batch/v1/namespaces/default/jobs/{self.job_name}"
            self.kube("delete", "--raw", uri, "-f", "-",
                      payload=canonical_json(_delete_options(self.job_uid)))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = self.get_job()
            pods = self.pods()
            if job is None and not pods:
                return
            for pod in pods:
                _owned_pod(pod, self.job_uid, self.labels, _hostname(self.scope.worker),
                           self.scope.images["subscriber"][1].immutable_ref)
            time.sleep(1)
        raise TimeoutError("Owned subscriber Job or Pod remains after foreground removal")

    def cleanup(self):
        errors = []
        for operation in (
            *(lambda publisher=publisher: self.cleanup_publisher(publisher)
              for publisher in reversed(self.publishers)), self.cleanup_job,
        ):
            try:
                operation()
            except Exception as exc:  # Attempt every independently owned cleanup.
                errors.append(str(exc))
        return errors


def _expected_roles(endpoints):
    common = (
        "commands.jsonl", "job.created.json", "job.final.json", "pod.json",
        "subscriber.inspect.json", "subscriber.image.json", "subscriber.cri",
        "subscriber.stdout", "subscriber.stderr", "metrics.json",
        "samples.csv", "measurement.json",
        "resources.requested.json", "resources.runtime.json", "subscriber.resources.json",
        "subscriber.runtime-version.txt", "subscriber.crictl-version.txt",
        "kernel_resources.json",
    )
    return (*common, *(f"publisher.{guest.vm_id}.{artifact}"
                       for guest in endpoints
                       for artifact in ("image.json", "inspect.json", "stdout", "stderr",
                                        "resources.json", "resources.inspect.json",
                                        "runtime-version.json")))


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Run the exact admitted classification workload and collect its evidence before teardown."""
    if _local_intent(experiment):
        from modules.benchmarks.image_classification import local_runtime  # pylint: disable=import-outside-toplevel
        return local_runtime.run_benchmark(
            experiment, plan, deployment, runner, staged, forwards, directory)
    if _endpoint_intent(experiment):
        from modules.benchmarks.image_classification import paired_runtime  # pylint: disable=import-outside-toplevel
        return paired_runtime.run_benchmark(
            experiment, plan, deployment, runner, staged, forwards, directory,
        )
    if _distributed_intent(experiment):
        from modules.benchmarks.image_classification import distributed_runtime  # pylint: disable=import-outside-toplevel
        return distributed_runtime.run_benchmark(
            experiment, plan, deployment, runner, staged, forwards, directory,
        )
    return _run_single(experiment, plan, deployment, runner, staged, forwards, directory)


# Keep the dispatcher interface and concrete procedure hooks together at this boundary.
# pylint: disable-next=too-many-arguments,too-many-positional-arguments
def _run_single(experiment, plan, deployment, runner, staged, forwards, directory, *,
                scope_factory=None, run_factory=None, roles_factory=None,
                procedure_id='image_classification'):
    """Share the existing owned single-worker MQTT lifecycle between concrete procedures."""
    scope_factory = _scope if scope_factory is None else scope_factory
    run_factory = _Run if run_factory is None else run_factory
    roles_factory = _expected_roles if roles_factory is None else roles_factory
    del runner  # The pilot runner decodes output; this procedure captures the raw streams.
    directory = Path(directory)
    scope = None
    run = None
    expected = roles_factory(())
    status = "invalid_input"
    detail = None
    cleanup = "not_started"
    cleanup_detail = None
    counts, metrics = {}, {}
    cause = None
    try:
        if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            raise ValueError("Expected a fresh pilot invocation token")
        scope = scope_factory(experiment, plan, deployment, staged, forwards)
        expected = roles_factory(scope.endpoints)
        (directory / "benchmark").mkdir(mode=0o700)
        run = run_factory(directory, scope, deployment, forwards, directory.name)
        run.save("resources.requested.json",
                 canonical_json(run.requested_resources()) + b"\n")
        run.publishers = tuple(
            _Publisher(guest, run.publisher_name(guest)) for guest in scope.endpoints
        )
        status = "launch_failed"
        run.prepare()
        run.create_publishers()
        status = "readiness_timeout"
        run.ready()
        status = "execution_failed"
        run.execute()
        status = "missing_required_data"
    except BaseException as exc:
        cause = exc
        detail = str(exc) or type(exc).__name__
        if status == "readiness_timeout" and not isinstance(exc, TimeoutError):
            status = "execution_failed"
    finally:
        if run is not None:
            try:
                collection_errors = run.collect()
                optional_metrics = run.measurements()
                if cause is None:
                    if collection_errors:
                        raise RuntimeError("; ".join(collection_errors))
                    raw = (directory / run.artifacts["subscriber.cri"]).read_bytes()
                    _, worker_lines = _cri_streams(raw)
                    publisher_lines = {
                        guest.vm_id: (directory / run.artifacts[f"publisher.{guest.vm_id}.stdout"])
                        .read_text(encoding="utf-8").splitlines()
                        for guest in scope.endpoints
                    }
                    counts, metrics = run.completion_metrics(worker_lines, publisher_lines)
                    metrics.update(optional_metrics)
                    run.save("metrics.json", canonical_json({"counts": counts, "metrics": metrics}))
                    if set(run.artifacts) != set(expected):
                        raise ValueError("Missing required classification artifacts")
                    status = "succeeded"
            except Exception as exc:
                if cause is None:
                    cause = exc
                    detail = str(exc) or type(exc).__name__
            finally:
                errors = run.cleanup()
                cleanup = "failed" if errors else "succeeded"
                cleanup_detail = "; ".join(errors) or None
    evidence = BenchmarkExecution(
        procedure_id, scope.options if scope else {}, expected,
        dict(run.artifacts) if run else {}, tuple(run.images) if run else (),
        tuple(run.placements) if run else (), counts, metrics, status, detail,
        cleanup, cleanup_detail,
    )
    if cause is not None or cleanup != "succeeded":
        raise BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Publish the portable classification result after coordinator deployment teardown."""
    expected = _expected_roles(())
    # Failures before workload execution still describe the selected backend. Read only
    # the same immutable lock bytes that the shared publisher subsequently authenticates.
    path = completion.directory / "experiment_lock.json"
    if path.is_file():
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() == completion.lock_sha256.removeprefix("sha256:"):
            settings = json.loads(raw).get("payload", {}).get("settings", {})
            assigned = set(settings.get("benchmark", {}).get("resolved_vm_ids", ()))
            pins = settings.get("benchmark", {}).get("config", {}).get("image_pins", {})
            if "combined" in pins:
                from modules.benchmarks.image_classification import local_runtime  # pylint: disable=import-outside-toplevel
                expected = local_runtime.expected_roles()
            elif any(vm["vm_id"] in assigned and vm["tier"] == "endpoint"
                   for vm in settings.get("infrastructure", {}).get("resources", ())):
                from modules.benchmarks.image_classification import paired_runtime  # pylint: disable=import-outside-toplevel
                publishers = [vm["vm_id"] for vm in settings["infrastructure"]["resources"]
                              if vm["vm_id"] not in assigned and vm["tier"] == "endpoint"]
                if len(publishers) == 1:
                    expected = paired_runtime.expected_roles(publishers[0])
                else:
                    from modules.benchmarks.image_classification import paired_group_runtime  # pylint: disable=import-outside-toplevel
                    pairs = settings['infrastructure']['network'].get('endpoint_pairs', ())
                    groups = paired_runtime.pair_assignments(assigned, publishers,
                        ((pair['first_vm_id'], pair['second_vm_id']) for pair in pairs))
                    expected = paired_group_runtime.expected_roles(groups)
    return publish_completion(
        completion, procedure_id="image_classification",
        expected_artifact_roles=expected,
        missing_detail="Classification evidence is missing", label="Classification",
    )


RUNTIME = BenchmarkRuntime("image_classification", preflight, run_benchmark, finalize_result)
