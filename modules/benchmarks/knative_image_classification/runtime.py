"""Run the first finite Knative image workload through normal admitted guest transports."""

from dataclasses import dataclass, field
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import shlex
import time
from uuid import UUID

from application.image_classification.src import knative_protocol as protocol
from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from infrastructure.pinned_image_registry import OwnedRegistry, SharedRegistry, StagedImage
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.runtime_receipt import canonical_json
from input.configuration.resolved_experiment import ResolvedExperiment
from modules.benchmarks.execution import (
    BenchmarkExecution, BenchmarkFailure, CaptureFailure, capture, publish_completion,
)
from modules.benchmarks.image_classification import resources
from modules.benchmarks import kernel_resources
from modules.benchmarks.knative_image_classification import contract, measurements, observations
from modules.benchmarks.knative_image_classification.publishers import Publisher
from modules.benchmarks.knative_signal_classification import measurements as signal_measurements
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.infrastructure.qemu.runtime import Deployment
from modules.runtime_dispatch import BenchmarkRuntime
from modules.software.knative.observations import ReadinessPending, verify_container
from modules.software.kubernetes.runtime_assets import check_cri_image, check_pause_container

_CID = re.compile(r"[0-9a-f]{64}")
_ARTIFACTS = ("commands.jsonl", "resources.requested.json", "service.requested.json",
              "namespace.created.json", "service.created.json", "service.final.json",
              "workload.final.json", "replicas.json", "publishers.json", "measurements.json",
              "kernel_resources.json")


def _pod_identity(pod):
    return (pod["pod_uid"], pod["node"],
            tuple(sorted((row["role"], row["container_id"]) for row in pod["containers"])))


class _PodReadRace(RuntimeError):
    """A raw failed read bound to the exact replica it attempted to inspect."""

    def __init__(self, pod, error):
        super().__init__(str(error))
        self.identity = _pod_identity(pod)


def preflight(prepared):
    """Admit the selected bounded worker, endpoint and autoscaling research range."""
    planned = contract.planned_scope(prepared.experiment, prepared.plan)
    options = prepared.experiment.benchmark.config
    if (not 1 <= len(planned.worker_ids) <= 2 or not 1 <= len(planned.endpoint_ids) <= 8
        or options["min_scale"] != 1 or not 1 <= options["max_scale"] <= 5):
        raise ValueError("Knative image runtime requires 1–2 workers, 1–8 endpoints, min1/max1–5")


def _uid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Missing canonical native Kubernetes UID")
    return value


def _scope(experiment, plan, deployment, staged, forwards, *, procedure=contract.PROCEDURE):
    planned = contract.planned_scope(experiment, plan, procedure=procedure)
    guests = {guest.vm_id: guest for guest in deployment.bindings}
    ids = {vm.vm_id for vm in experiment.infrastructure.resources}
    if (len(guests) != len(deployment.bindings) or set(guests) != ids
        or any(not isinstance(guest, GuestBinding) for guest in guests.values())
        or any(len({getattr(guest, key) for guest in guests.values()}) != len(guests)
               for key in ("ip", "name", "uuid"))):
        raise ValueError("Knative workload requires exact admitted guest bindings")
    if (not isinstance(forwards, RegistryForwards)
        or not isinstance(forwards.registry, (OwnedRegistry, SharedRegistry))):
        raise ValueError("Knative workload requires typed owned registry forwards")
    registry = forwards.registry
    if ((isinstance(registry, OwnedRegistry) and registry.listener_nonce is None)
        or registry.loopback != registry.guest_authority):
        raise ValueError("Knative workload requires its authenticated loopback registry")
    forwarded = {guest.vm_id: guest for guest in forwards.guests}
    if (len(forwarded) != len(forwards.guests)
        or any(guests.get(vm_id) != guest for vm_id, guest in forwarded.items())):
        raise ValueError("Knative workload forwarding guest identity differs")
    phase, = (phase for phase in plan.phases if phase.phase == "benchmark")
    declarations = (*phase.images, planned.queue, planned.pause)
    images = {}
    for declaration in declarations:
        matches = [image for image in staged if isinstance(image, StagedImage)
                   and (declaration.owner, declaration.role) in image.bindings]
        if len(matches) != 1:
            raise ValueError("Missing or duplicate staged Knative workload image")
        image, = matches
        destination = registry.destination(declaration)
        expected = (registry.guest_authority + "/" + destination.partition(":")[0]
                    + "@" + declaration.source_digest)
        # pylint: disable=too-many-boolean-expressions
        if (image.local_name != declaration.local_name or image.immutable_ref != expected
            or image.identity.manifest_digest != declaration.source_digest
            or image.identity.config_digest != declaration.expected_config_digest
            or image.identity.platform != "linux/amd64"
            or not set(declaration.target_vm_ids) <= set(forwarded)):
            raise ValueError("Staged Knative workload image or consumer binding differs")
        images[declaration.role] = (declaration, image)
    for guest in guests.values():
        if str(IPv4Address(guest.ip)) != guest.ip:
            raise ValueError("Invalid admitted Knative workload address")
        _uid(guest.uuid)
    forwards.assert_live()
    return planned, guests, images


@dataclass
class _Run:
    """One fixed-shape workload and the raw observations needed for independent review."""

    # Properties expose admitted identities without copying mutable transport state.
    # pylint: disable=too-many-public-methods
    directory: Path
    experiment: ResolvedExperiment
    plan: object
    deployment: Deployment
    forwards: RegistryForwards
    planned: contract.PlannedScope
    guests: dict
    images: dict
    artifacts: dict = field(default_factory=dict)
    observed: dict = field(default_factory=dict)
    placements: dict = field(default_factory=dict)
    namespace_uid: str | None = None
    service_uid: str | None = None
    publishers: tuple[Publisher, ...] = field(init=False)
    publisher_elapsed_ns: int | None = None
    command_deadline: float | None = None
    host: str | None = None
    initial_proof: dict | None = None
    replica_timeline: list = field(default_factory=list)
    native_pods: dict = field(default_factory=dict)
    namespace_create_attempted: bool = False

    def __post_init__(self):
        self.publishers = tuple(Publisher(self, self.guests[vm_id])
                                for vm_id in self.planned.endpoint_ids)

    @property
    def expected_artifacts(self):
        """Bind required evidence to every planned endpoint before any runtime effect."""
        return (*_ARTIFACTS,
                *(("references.json",) if self.procedure == contract.SIGNAL_PROCEDURE else ()),
                *(role for publisher in self.publishers
                              for role in publisher.required_artifacts))

    @property
    def token(self):
        """Return the coordinator's unique invocation token."""
        return self.directory.name

    @property
    def namespace(self):
        """Return the workload's exclusively created namespace."""
        return "continuum-" + self.token

    @property
    def options(self):
        """Return the already resolved finite workload configuration."""
        return self.experiment.benchmark.config

    @property
    def procedure(self):
        """Return the exact installed procedure admitted before runtime effects."""
        return self.experiment.benchmark.descriptor.name

    @property
    def service(self):
        """Keep service names consistent with the selected finite workload."""
        return contract.service_name(self.procedure)

    @property
    def controller(self):
        """Return the exact assigned controller guest."""
        return self.guests[self.planned.controller_id]

    @property
    def workers(self):
        """Bind each native worker name to its exact admitted guest."""
        return {self.guests[vm_id].name.replace("_", ""): self.guests[vm_id]
                for vm_id in self.planned.worker_ids}


    @property
    def route(self):
        """Use only the admitted controller address as the HTTP socket destination."""
        return "http://" + self.controller.ip + ":31080/classify"

    def save(self, name, value):
        """Write one immutable raw or structured artifact into the existing result bundle."""
        raw = value if isinstance(value, bytes) else canonical_json(value) + b"\n"
        path = self.directory / "benchmark" / name
        with path.open("xb") as stream:
            stream.write(raw)
        self.artifacts[name] = "benchmark/" + name

    def command(self, guest, arguments, *, payload=None, timeout=30, streams=False):
        """Capture actual streams/status for one pinned guest command before interpreting it."""
        ordinal = len(tuple((self.directory / "benchmark").glob("query-*.json")))
        prefix = f"query-{ordinal}"
        argv = ["/usr/bin/ssh", *scoped_ssh_options(self.deployment.known_hosts),
                "-T", "-i", str(self.deployment.ssh_key), "--",
                guest_login_name(guest.name) + "@" + guest.ip, shlex.join(arguments)]
        status, output, error = None, b"", b""
        failure = None
        try:
            if self.command_deadline is not None:
                timeout = min(timeout, self.command_deadline - time.monotonic())
                if timeout <= 0:
                    raise TimeoutError("Knative publisher group deadline exceeded")
            status, output, error = capture(argv, payload, timeout)
        except BaseException as caught:
            if isinstance(caught, CaptureFailure):
                output, error = caught.stdout, caught.stderr
            failure = caught
            raise
        finally:
            self.save(prefix + ".stdout", output)
            self.save(prefix + ".stderr", error)
            self.save(prefix + ".json", {"vm_id": guest.vm_id, "argv": list(arguments),
                "returncode": status, "failure": type(failure).__name__ if failure else None,
                "streams_complete": failure is None})
            with (self.directory / "benchmark/commands.jsonl").open("ab") as stream:
                stream.write(canonical_json({"query": prefix, "vm_id": guest.vm_id,
                                             "returncode": status}) + b"\n")
            self.artifacts["commands.jsonl"] = "benchmark/commands.jsonl"
        if status:
            raise RuntimeError("Knative workload command failed: " + " ".join(arguments[:3]))
        return (output, error) if streams else output

    def kube(self, *arguments, payload=None, timeout=30):
        """Invoke the controller's configured kubectl through pinned SSH."""
        return self.command(self.controller,
            ("kubectl", "--request-timeout=10s", *arguments), payload=payload, timeout=timeout)

    def get(self, resource, name=None, *, namespace=True):
        """Read native Kubernetes objects in the owned namespace by default."""
        arguments = ["get", resource]
        if name:
            arguments.append(name)
        if namespace:
            arguments.extend(("-n", self.namespace))
        return json.loads(self.kube(*arguments, "-o", "json"))


    def owned(self, obj, name, uid):
        """Reject a different name, UID or invocation ownership label."""
        metadata = obj["metadata"]
        if (metadata.get("name") != name or _uid(metadata.get("uid")) != uid
            or any(metadata.get("labels", {}).get(key) != value
                   for key, value in contract.labels(self.token, self.procedure).items())):
            raise ValueError("Refusing changed Knative workload identity or ownership")

    def observe(self, role, guest, image_id):
        """Record actual image identity and placement once per role and guest."""
        declaration, image = self.images[role]
        key = role, guest.vm_id
        self.observed[key] = {"role": role, "vm_id": guest.vm_id,
            "source_ref": declaration.source_ref, "staged_ref": image.immutable_ref,
            "manifest_digest": image.identity.manifest_digest,
            "config_digest": image.identity.config_digest, "observed_image_id": image_id}
        self.placements[key] = {"role": role, "vm_id": guest.vm_id, "guest_name": guest.name,
                                "runtime_node": guest.name.replace("_", "")}

    def launch(self):
        """Create the fresh namespace and fixed service without adopting existing objects."""
        self.forwards.assert_live()
        existing = self.kube("get", "namespace", self.namespace, "--ignore-not-found", "-o", "name")
        if existing.strip():
            raise ValueError("Refusing existing Knative benchmark namespace")
        namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {
            "name": self.namespace, "labels": contract.labels(self.token, self.procedure)}}
        self.namespace_create_attempted = True
        created = json.loads(self.kube("create", "-f", "-", "-o", "json",
                                       payload=canonical_json(namespace)))
        self.namespace_uid = _uid(created["metadata"]["uid"])
        self.owned(created, self.namespace, self.namespace_uid)
        self.save("namespace.created.json", created)
        manifest = contract.service_manifest(self.namespace, self.token,
            tuple(self.guests[vm_id].name.replace("_", "") for vm_id in self.planned.worker_ids),
            self.images["function"][1].immutable_ref, self.options, procedure=self.procedure)
        self.save("service.requested.json", manifest)
        created = json.loads(self.kube("create", "-f", "-", "-o", "json",
                                       payload=canonical_json(manifest)))
        self.service_uid = _uid(created["metadata"]["uid"])
        self.owned(created, self.service, self.service_uid)
        self.save("service.created.json", created)

    def snapshot(self, *, require_ready=True):
        """Read and validate the ready service and its complete controller ancestry."""
        service = self.get("services.serving.knative.dev", self.service)
        self.owned(service, self.service, self.service_uid)
        snapshot = {"service": service}
        for key in ("configurations", "revisions", "deployments", "replicasets", "pods"):
            resource = (key + ".serving.knative.dev"
                        if key in ("configurations", "revisions") else key)
            snapshot[key] = self.get(resource)
        proof = observations.verify(
            snapshot, namespace=self.namespace, service_uid=self.service_uid,
            workers=tuple(self.workers), options=self.options, require_ready=require_ready,
            procedure=self.procedure,
            references={role: self.images[role][1].immutable_ref
                        for role in ("function", "queue-proxy")})
        self.replica_timeline.append({"controller_monotonic_ns": time.monotonic_ns(),
                                     "proof": proof})
        if self.initial_proof is not None:
            if self.options["max_scale"] == 1:
                unchanged = proof == self.initial_proof
            else:
                unchanged = all(proof[key] == self.initial_proof[key]
                                for key in ("host", "revision", "ancestry"))
            if not unchanged:
                raise ValueError("Knative workload ancestry or fixed replica changed")
        return snapshot, proof

    def ready(self):
        """Wait only for correctly owned incomplete descendants, under one finite deadline."""
        deadline = time.monotonic() + 600
        self.command_deadline = deadline
        try:
            while True:
                try:
                    self.forwards.assert_live()
                    _snapshot, proof = self.native_snapshot()
                    self.initial_proof = proof
                    self.host = proof["host"]
                    for publisher in self.publishers:
                        publisher.probe_route()
                    return
                except ReadinessPending:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Knative function readiness deadline exceeded") from None
                    time.sleep(min(3, max(0, deadline - time.monotonic())))
        finally:
            self.command_deadline = None

    def publisher(self):
        """Prepare every endpoint before sequential starts under one shared deadline."""
        for publisher in self.publishers:
            publisher.prepare()
        started = time.monotonic_ns()
        self.command_deadline = time.monotonic() + self.options["timeout_seconds"]
        try:
            for publisher in self.publishers:
                if time.monotonic() >= self.command_deadline:
                    raise TimeoutError("Knative publisher group deadline exceeded")
                publisher.start()
            next_snapshot = time.monotonic()
            while True:
                self.forwards.assert_live()
                if time.monotonic() >= self.command_deadline:
                    raise TimeoutError("Knative publisher group deadline exceeded")
                if time.monotonic() >= next_snapshot:
                    self.native_snapshot(require_ready=False)
                    next_snapshot = time.monotonic() + 5
                complete = tuple(publisher.complete() for publisher in self.publishers)
                if time.monotonic() >= self.command_deadline:
                    raise TimeoutError("Knative publisher group deadline exceeded")
                if all(complete):
                    self.publisher_elapsed_ns = time.monotonic_ns() - started
                    return
                time.sleep(min(1, max(0, self.command_deadline - time.monotonic())))
        finally:
            # Collection and independent cleanup retain their own bounded command timeouts.
            self.command_deadline = None

    def collect(self):
        """Retain all participants even when one has failed or remains uncertain."""
        native = [row for rows in self.native_pods.values() for row in rows]
        publishers = [{"vm_id": publisher.guest.vm_id, "samples": publisher.kernel_samples}
                      for publisher in self.publishers]
        complete = (bool(native)
            and all(len(row.get("kernel_resources", ())) == 2 for row in native)
            and all(any(sample["status"] == "observed" for sample in row["samples"])
                    for row in publishers))
        self.save("kernel_resources.json", {"status": "complete" if complete else "incomplete",
            "pods": native, "publishers": publishers,
            "limits": "point observations in the guest kernel; shared ancestors do not establish "
                      "exclusive capacity; no continuous usage, peak or physical-host cap claim"})
        self.save("replicas.json", {"observations": self.replica_timeline,
            "native_pods": native,
            "limits": "sampled API, native policy and kernel points; no continuous kernel proof"})
        errors = []
        for publisher in self.publishers:
            errors.extend(f"publisher-{publisher.guest.vm_id}: " + error
                          for error in publisher.collect())
        self.save("publishers.json", {
            "start_policy": "all prepared, then sequential controller-issued starts",
            "controller_window": ("before first start through last observed completion; "
                                  "includes RPCs"),
            "controller_elapsed_ns": self.publisher_elapsed_ns,
            "participants": [{"vm_id": publisher.guest.vm_id,
                "publisher_id": publisher.guest.name, "container_id": publisher.container_id,
                "create_attempted": publisher.create_attempted,
                "artifacts": list(publisher.required_artifacts)} for publisher in self.publishers]})
        return errors

    def verify_native(self):
        """Bind the measured revision to actual CRI containers, images and sandbox."""
        self.command_deadline = time.monotonic() + 180
        try:
            snapshot, _proof = self.native_snapshot(force=True)
        finally:
            self.command_deadline = None
        self.save("service.final.json", snapshot["service"])
        self.save("workload.final.json", snapshot)

    def native_snapshot(self, *, force=False, require_ready=True):
        """Allow one refresh only when a CRI read raced an observed replica replacement."""
        snapshot, proof = self.snapshot(require_ready=require_ready)
        try:
            self.bind_ready_pods(proof, force=force)
        except _PodReadRace as error:
            # Unrelated peer churn cannot authorize retrying the same failed identity.
            refreshed, rebound = self.snapshot(require_ready=require_ready)
            if (self.options["max_scale"] == 1 or error.identity in {
                    _pod_identity(pod) for pod in rebound["pods"] if pod["ready"]}):
                raise
            self.bind_ready_pods(rebound, force=force)
            return refreshed, rebound
        return snapshot, proof

    def bind_ready_pods(self, proof, *, force=False):
        """Keep per-Pod receipts even when role/VM image summaries are deduplicated."""
        for pod in proof["pods"]:
            if not pod["ready"]:
                continue
            key = _pod_identity(pod)
            if force or key not in self.native_pods:
                try:
                    receipt = self.bind_pod(pod)
                except (RuntimeError, CaptureFailure) as error:
                    self.replica_timeline.append({"controller_monotonic_ns": time.monotonic_ns(),
                        "native_read_failed": {"pod": pod, "error": str(error)}})
                    raise _PodReadRace(pod, error) from error
                self.native_pods.setdefault(key, []).append(receipt)

    def bind_pod(self, proof):
        """Bind one ready Pod's function, queue and pause on its actual worker."""
        worker = self.workers[proof["node"]]
        first_query = len(tuple((self.directory / "benchmark").glob("query-*.json")))
        kernel = []
        for observed in proof["containers"]:
            role = observed["role"]
            image = self.images[role][1]
            actual = json.loads(self.command(worker,
                ("sudo", "-n", "crictl", "inspect", "-o", "json", observed["container_id"])))
            verify_container(actual, observed, image.identity.config_digest)
            if role == "function":
                resources.cri_policy(actual, resources.allocations(self.options)["subscriber"])
            allocation = (resources.allocations(self.options)["subscriber"] if role == "function"
                          else {"cpu_millicores": 1000, "memory_bytes": 256 * 2**20})
            request = {"pid": actual["info"]["pid"], "container_id": observed["container_id"],
                       "runtime": "cri", "pod_uid": proof["pod_uid"]}
            sample = self.sample_kernel(worker, request, allocation)
            rechecked = json.loads(self.command(worker,
                ("sudo", "-n", "crictl", "inspect", "-o", "json", observed["container_id"])))
            verify_container(rechecked, observed, image.identity.config_digest)
            if rechecked["info"]["pid"] != request["pid"]:
                raise ValueError("Native process changed around kernel collection")
            kernel.append({"role": role, **sample})
            actual_image = json.loads(self.command(worker,
                ("sudo", "-n", "crictl", "inspecti", "-o", "json", image.immutable_ref)))
            check_cri_image(actual_image, image.immutable_ref, image.identity.config_digest)
            self.observe(role, worker, actual["status"]["imageId"])
        sandboxes = json.loads(self.command(worker,
            ("sudo", "-n", "crictl", "pods", "--label", "io.kubernetes.pod.uid=" + proof["pod_uid"],
             "-o", "json")))["items"]
        if not sandboxes:
            raise RuntimeError("Knative workload sandbox disappeared during native reads")
        if len(sandboxes) != 1:
            raise ValueError("Expected one native Knative workload sandbox")
        sandbox, = sandboxes
        if (sandbox["metadata"].get("uid") != proof["pod_uid"]
            or sandbox["metadata"].get("namespace") != self.namespace
            or _CID.fullmatch(sandbox["id"]) is None):
            raise ValueError("Knative workload sandbox Pod identity differs")
        pause = self.images["pause"][1]
        actual = json.loads(self.command(worker,
            ("sudo", "-n", "crictl", "inspectp", "-o", "json", sandbox["id"])))
        alias = pause.immutable_ref.split("/", 1)[0] + "/" + pause.local_name
        check_pause_container(actual, sandbox["id"], pause.immutable_ref, alias)
        actual_image = json.loads(self.command(worker,
            ("sudo", "-n", "crictl", "inspecti", "-o", "json", pause.immutable_ref)))
        check_cri_image(actual_image, pause.immutable_ref, pause.identity.config_digest)
        self.observe("pause", worker, actual_image["status"]["id"])
        last_query = len(tuple((self.directory / "benchmark").glob("query-*.json")))
        return {"pod": proof, "vm_id": worker.vm_id, "kernel_resources": kernel,
                "queries": [f"query-{index}" for index in range(first_query, last_query)]}

    def sample_kernel(self, guest, request, allocation):
        """Keep the raw native query before validating actual guest-kernel policy and counters."""
        index = len(tuple((self.directory / "benchmark").glob("query-*.json")))
        try:
            raw = json.loads(self.command(guest, kernel_resources.arguments(request)))
        except RuntimeError as error:
            raise ValueError("Kernel collector read failed without disappearance proof") from error
        proof = kernel_resources.verify(raw, request, allocation)
        if proof["status"] != "matches" or proof["usage"]["memory_events"]["oom_kill"]:
            raise ValueError("Native kernel policy is restricted or reports OOM kills")
        return {"request": request, "proof": proof, "query": f"query-{index}"}

    def cleanup(self):
        """Attempt each independent removal only after rechecking its exact owned identity."""
        errors = []
        for publisher in self.publishers:
            errors.extend(f"publisher-{publisher.guest.vm_id}: " + error
                          for error in publisher.cleanup())
        if self.namespace_create_attempted and self.namespace_uid is None:
            errors.append("namespace create result uncertain; refusing to adopt by name")
        if self.namespace_uid:
            try:
                namespace = self.get("namespace", self.namespace, namespace=False)
                self.owned(namespace, self.namespace, self.namespace_uid)
                self.kube("delete", "namespace", self.namespace, "--wait=true", "--timeout=120s",
                          timeout=150)
            except Exception as error:  # pylint: disable=broad-except
                errors.append("namespace: " + str(error))
        return errors


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory, *,
                  procedure=contract.PROCEDURE, signal_references=None):
    """Run the admitted first slice and retain failure evidence before independent cleanup."""
    # The shared runtime adapter supplies these seven independently admitted inputs.
    # pylint: disable=too-many-positional-arguments
    del runner
    directory = Path(directory)
    run, cause, detail = None, None, None
    status, cleanup, cleanup_detail = "invalid_input", "not_started", None
    counts, metrics = {}, {}
    try:
        if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            raise ValueError("Expected a fresh invocation token")
        contract.service_name(procedure)
        if (procedure == contract.SIGNAL_PROCEDURE) != (signal_references is not None):
            raise ValueError("Expected only the selected workload's admitted reference inputs")
        planned, guests, images = _scope(experiment, plan, deployment, staged, forwards,
                                         procedure=procedure)
        (directory / "benchmark").mkdir(mode=0o700)
        run = _Run(directory, experiment, plan, deployment, forwards, planned, guests, images)
        if signal_references is not None:
            run.save("references.json", signal_references.payload)
        requested = resources.requested_record(run.options)
        requested["unit_policy"]["source"] = (
            "docs/development/reproduction_inventory.md: " + (
                "R06 tomato signal pilot" if procedure == contract.SIGNAL_PROCEDURE else
                "R01 Figure 7 and the selected Knative case"))
        run.save("resources.requested.json", requested)
        status = "launch_failed"
        run.launch()
        status = "readiness_timeout"
        run.ready()
        status = "execution_failed"
        run.publisher()
        run.verify_native()
        status = "missing_required_data"
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
        if status == "readiness_timeout" and not isinstance(error, TimeoutError):
            status = "execution_failed"
    finally:
        if run is not None:
            try:
                collection_errors = run.collect()
                if cause is None:
                    if collection_errors:
                        raise ValueError("; ".join(collection_errors))
                    if procedure == contract.SIGNAL_PROCEDURE:
                        extractor, expected = signal_measurements, {"references": signal_references}
                    else:
                        extractor = measurements
                        expected = {"fixture": protocol.load_fixture(
                            Path(__file__).resolve().parents[3]
                            / "application/image_classification/src/assets/inputs.json")}
                    measured = {}
                    for publisher in run.publishers:
                        measured[publisher.guest.vm_id] = extractor.extract(
                            (directory / run.artifacts[publisher.artifact("stdout")]).read_bytes(),
                            **expected, run_id=run.token, publisher_id=publisher.guest.name,
                            count=run.options["count"], frequency_hz=run.options["frequency_hz"],
                            route=run.route, host_header=run.host)
                    counts, metrics = extractor.combine(measured,
                        endpoint_ids=run.planned.endpoint_ids, count=run.options["count"],
                        controller_elapsed_ns=run.publisher_elapsed_ns)
                    run.save("measurements.json", {"publishers": {str(key): value
                                                  for key, value in measured.items()},
                        "controller_elapsed_ns": run.publisher_elapsed_ns})
                    if not set(run.expected_artifacts) <= set(run.artifacts):
                        raise ValueError("Missing required Knative workload artifacts")
                    status = "succeeded"
            except Exception as error:  # pylint: disable=broad-except
                if cause is None:
                    cause, detail = error, str(error) or type(error).__name__
            finally:
                errors = run.cleanup()
                cleanup = "failed" if errors else "succeeded"
                cleanup_detail = "; ".join(errors) or None
    inputs = {key: value for key, value in experiment.benchmark.config.items()
              if key != "image_pins"}
    inputs.update(backend="knative")
    if signal_references is not None:
        inputs.update(input_set="r06-tomato-v1",
            reference_sha256=signal_references.fixture.reference_sha256,
            model_sha256=signal_references.fixture.model_sha256,
            recipe_sha256=signal_measurements.protocol.RECIPE_SHA256)
    else:
        inputs.update(asset_manifest_sha256=protocol.MANIFEST_SHA256)
    expected = run.expected_artifacts if run else _ARTIFACTS
    evidence = BenchmarkExecution(procedure, inputs, expected,
        dict(run.artifacts) if run else {}, tuple(run.observed.values()) if run else (),
        tuple(run.placements.values()) if run else (), counts, metrics, status, detail,
        cleanup, cleanup_detail)
    if cause is not None or cleanup != "succeeded":
        raise BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion, *, procedure=contract.PROCEDURE):
    """Publish the same portable result contract after deployment teardown."""
    return publish_completion(completion, procedure_id=procedure,
        expected_artifact_roles=_ARTIFACTS, missing_detail="Knative workload evidence is missing",
        label="Knative " + contract.service_name(procedure))


RUNTIME = BenchmarkRuntime(contract.PROCEDURE, preflight, run_benchmark, finalize_result)
