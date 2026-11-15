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
from infrastructure.pinned_image_registry import OwnedRegistry, StagedImage
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.runtime_receipt import canonical_json
from input.configuration.resolved_experiment import ResolvedExperiment
from modules.benchmarks.execution import (
    BenchmarkExecution, BenchmarkFailure, CaptureFailure, capture, docker_image_matches,
    owned_docker_container_matches, publish_completion,
)
from modules.benchmarks.image_classification import resources
from modules.benchmarks.knative_image_classification import contract, measurements, observations
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.infrastructure.qemu.runtime import Deployment
from modules.runtime_dispatch import BenchmarkRuntime
from modules.software.knative.observations import ReadinessPending, verify_container
from modules.software.kubernetes.runtime_assets import check_cri_image, check_pause_container

_CID = re.compile(r"[0-9a-f]{64}")
_ARTIFACTS = ("commands.jsonl", "resources.requested.json", "service.requested.json",
              "namespace.created.json", "service.created.json", "service.final.json",
              "workload.final.json", "publisher.created.json", "publisher.final.json",
              "publisher.stdout", "publisher.stderr", "measurements.json", "route.probe.http")


def preflight(prepared):
    """Admit only the first fixed-replica, single-worker, single-endpoint functional slice."""
    planned = contract.planned_scope(prepared.experiment, prepared.plan)
    options = prepared.experiment.benchmark.config
    if (len(planned.worker_ids) != 1 or len(planned.endpoint_ids) != 1
        or options["min_scale"] != 1 or options["max_scale"] != 1):
        raise ValueError("The first Knative image runtime requires one worker/endpoint and scale1")


def _uid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Missing canonical native Kubernetes UID")
    return value


def _scope(experiment, plan, deployment, staged, forwards):
    planned = contract.planned_scope(experiment, plan)
    guests = {guest.vm_id: guest for guest in deployment.bindings}
    ids = {vm.vm_id for vm in experiment.infrastructure.resources}
    if (len(guests) != len(deployment.bindings) or set(guests) != ids
        or any(not isinstance(guest, GuestBinding) for guest in guests.values())
        or len({guest.ip for guest in guests.values()}) != len(guests)):
        raise ValueError("Knative workload requires exact admitted guest bindings")
    if (not isinstance(forwards, RegistryForwards)
        or not isinstance(forwards.registry, OwnedRegistry)):
        raise ValueError("Knative workload requires typed owned registry forwards")
    registry = forwards.registry
    if registry.listener_nonce is None or registry.loopback != registry.guest_authority:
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
        expected = (registry.guest_authority + "/" + declaration.local_name.partition(":")[0]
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
    publisher_id: str | None = None
    publisher_image_id: str | None = None
    docker_directory_created: bool = False
    host: str | None = None
    initial_proof: dict | None = None
    namespace_create_attempted: bool = False
    publisher_create_attempted: bool = False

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
    def controller(self):
        """Return the exact assigned controller guest."""
        return self.guests[self.planned.controller_id]

    @property
    def worker(self):
        """Return the first slice's sole worker guest."""
        return self.guests[self.planned.worker_ids[0]]

    @property
    def endpoint(self):
        """Return the first slice's sole publisher guest."""
        return self.guests[self.planned.endpoint_ids[0]]

    @property
    def docker_directory(self):
        """Return the private invocation-specific Docker client configuration directory."""
        return "/tmp/continuum-knative-docker-" + self.token

    @property
    def publisher_name(self):
        """Return the uniquely created endpoint container name."""
        return "knative-publisher-" + self.token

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

    def docker(self, *arguments, timeout=30):
        """Invoke the admitted endpoint's explicitly selected local Docker daemon."""
        return self.command(self.endpoint, ("/usr/bin/docker", "--host=unix:///var/run/docker.sock",
                            "--config", self.docker_directory, *arguments), timeout=timeout)

    def owned(self, obj, name, uid):
        """Reject a different name, UID or invocation ownership label."""
        metadata = obj["metadata"]
        if (metadata.get("name") != name or _uid(metadata.get("uid")) != uid
            or any(metadata.get("labels", {}).get(key) != value
                   for key, value in contract.labels(self.token).items())):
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
            "name": self.namespace, "labels": contract.labels(self.token)}}
        self.namespace_create_attempted = True
        created = json.loads(self.kube("create", "-f", "-", "-o", "json",
                                       payload=canonical_json(namespace)))
        self.namespace_uid = _uid(created["metadata"]["uid"])
        self.owned(created, self.namespace, self.namespace_uid)
        self.save("namespace.created.json", created)
        manifest = contract.service_manifest(self.namespace, self.token,
            tuple(self.guests[vm_id].name.replace("_", "") for vm_id in self.planned.worker_ids),
            self.images["function"][1].immutable_ref, self.options)
        self.save("service.requested.json", manifest)
        created = json.loads(self.kube("create", "-f", "-", "-o", "json",
                                       payload=canonical_json(manifest)))
        self.service_uid = _uid(created["metadata"]["uid"])
        self.owned(created, contract.SERVICE, self.service_uid)
        self.save("service.created.json", created)

    def snapshot(self):
        """Read and validate the ready service and its complete controller ancestry."""
        service = self.get("services.serving.knative.dev", contract.SERVICE)
        self.owned(service, contract.SERVICE, self.service_uid)
        snapshot = {"service": service}
        for key in ("configurations", "revisions", "deployments", "replicasets", "pods"):
            resource = (key + ".serving.knative.dev"
                        if key in ("configurations", "revisions") else key)
            snapshot[key] = self.get(resource)
        proof = observations.verify(
            snapshot, namespace=self.namespace, service_uid=self.service_uid,
            worker=self.worker.name.replace("_", ""), options=self.options,
            references={role: self.images[role][1].immutable_ref
                        for role in ("function", "queue-proxy")})
        return snapshot, proof

    def ready(self):
        """Wait only for correctly owned incomplete descendants, under one finite deadline."""
        deadline = time.monotonic() + 600
        while True:
            try:
                self.forwards.assert_live()
                _snapshot, proof = self.snapshot()
                self.initial_proof = proof
                self.host = proof["host"]
                self.probe_route()
                return
            except ReadinessPending:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Knative function readiness deadline exceeded") from None
                time.sleep(3)

    def probe_route(self):
        """Require the assigned endpoint to reach the ready function through actual ingress."""
        raw = self.command(self.endpoint, ("/usr/bin/curl", "--disable", "--noproxy", "*",
            "--proto", "=http", "--http1.1", "--silent", "--show-error", "--max-time", "10",
            "--max-filesize", "65536", "--include", "--header", "Host: " + self.host,
            self.route.removesuffix("/classify") + "/healthz"), timeout=15)
        # Curl's normal HTTP-error behavior retains headers/body here; strict status validation
        # follows. Transport failures still fail command() with their actual partial streams.
        self.save("route.probe.http", raw)
        headers, separator, body = raw.partition(b"\r\n\r\n")
        status = headers.split(b"\r\n", 1)[0].split()
        if (not separator or len(status) < 2 or status[1] != b"200"
            or not status[0].startswith(b"HTTP/")):
            response = headers.split(b"\r\n", 1)[0][:200].decode("ascii", "replace")
            raise ValueError("Endpoint Knative health route did not return HTTP 200: " + response)
        health = json.loads(body)
        if (not isinstance(health, dict) or set(health) != {"ready"}
            or health["ready"] is not True):
            raise ValueError("Unexpected function health response through Knative ingress")

    def publisher(self):
        """Create and run one finite resource-limited HTTP publisher."""
        self.forwards.assert_live()
        self.command(self.endpoint, ("mkdir", "-m", "700", "--", self.docker_directory))
        self.docker_directory_created = True
        image = self.images["publisher"][1]
        self.docker("pull", image.immutable_ref, timeout=120)
        inspected, = json.loads(self.docker("image", "inspect", image.immutable_ref))
        if not docker_image_matches(inspected, image.immutable_ref,
                                    image.identity.manifest_digest, image.identity.config_digest):
            raise ValueError("Publisher Docker image differs from its verified input")
        self.publisher_image_id = inspected["Id"]
        allocation = resources.allocations(self.options)["publisher"]
        arguments = ["create", "--name", self.publisher_name, "--network", "host",
                     "--cpus", str(allocation["cpu_millicores"] / 1000),
                     "--memory", str(allocation["memory_bytes"]), "--read-only",
                     "--tmpfs", "/tmp:rw,nosuid,nodev,size=16m"]
        for key, value in contract.labels(self.token).items():
            arguments.extend(("--label", key + "=" + value))
        arguments.extend((image.immutable_ref, "--route", self.route, "--host-header", self.host,
                          "--run-id", self.token, "--publisher-id", self.endpoint.name,
                          "--count", str(self.options["count"]),
                          "--frequency-hz", str(self.options["frequency_hz"])))
        self.publisher_create_attempted = True
        cid = self.docker(*arguments).decode().strip()
        if _CID.fullmatch(cid) is None:
            raise ValueError("Missing newly created publisher container identity")
        self.publisher_id = cid
        inspected = self.inspect_publisher()
        self.save("publisher.created.json", inspected)
        self.observe("publisher", self.endpoint, inspected["Image"])
        self.docker("start", self.publisher_id)
        deadline = time.monotonic() + self.options["timeout_seconds"]
        next_snapshot = time.monotonic()
        while True:
            self.forwards.assert_live()
            if time.monotonic() >= next_snapshot:
                _snapshot, proof = self.snapshot()
                if proof != self.initial_proof:
                    raise ValueError("Knative replica or container changed while publishing")
                next_snapshot = time.monotonic() + 5
            inspected = self.inspect_publisher()
            state = inspected["State"]
            if not state["Running"]:
                if state["Status"] != "exited" or state["ExitCode"] != 0 or state["OOMKilled"]:
                    raise RuntimeError("Knative publisher failed: " + str(state))
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Knative publisher execution deadline exceeded")
            time.sleep(1)

    def inspect_publisher(self):
        """Bind native Docker identity, ownership, networking and configured resources."""
        record, = json.loads(self.docker("inspect", self.publisher_id))
        if not owned_docker_container_matches(record, self.publisher_id, self.publisher_name,
                contract.labels(self.token), self.images["publisher"][1].immutable_ref,
                self.publisher_image_id):
            raise ValueError("Refusing changed Knative publisher container identity")
        if record["HostConfig"].get("NetworkMode") != "host":
            raise ValueError("Knative publisher network differs")
        resources.docker_policy(record, resources.allocations(self.options)["publisher"])
        return record

    def collect(self):
        """Preserve partial publisher output independently of success and workload teardown."""
        errors = []
        if self.publisher_id:
            try:
                self.save("publisher.final.json", self.inspect_publisher())
            except Exception as error:  # pylint: disable=broad-except
                errors.append(str(error))
            try:
                output, error = self.command(self.endpoint,
                    ("/usr/bin/docker", "--host=unix:///var/run/docker.sock", "--config",
                     self.docker_directory, "logs", self.publisher_id), streams=True)
                self.save("publisher.stdout", output)
                self.save("publisher.stderr", error)
            except Exception as error:  # pylint: disable=broad-except
                errors.append(str(error))
        return errors

    def verify_native(self):
        """Bind the measured revision to actual CRI containers, images and sandbox."""
        snapshot, proof = self.snapshot()
        if proof != self.initial_proof:
            raise ValueError("Knative workload revision, Pod or container changed during the run")
        self.save("service.final.json", snapshot["service"])
        self.save("workload.final.json", snapshot)
        for observed in proof["containers"]:
            role = observed["role"]
            image = self.images[role][1]
            actual = json.loads(self.command(self.worker,
                ("sudo", "-n", "crictl", "inspect", "-o", "json", observed["container_id"])))
            verify_container(actual, observed, image.identity.config_digest)
            if role == "function":
                resources.cri_policy(actual, resources.allocations(self.options)["subscriber"])
            actual_image = json.loads(self.command(self.worker,
                ("sudo", "-n", "crictl", "inspecti", "-o", "json", image.immutable_ref)))
            check_cri_image(actual_image, image.immutable_ref, image.identity.config_digest)
            self.observe(role, self.worker, actual["status"]["imageId"])
        sandboxes = json.loads(self.command(self.worker,
            ("sudo", "-n", "crictl", "pods", "--label", "io.kubernetes.pod.uid=" + proof["pod_uid"],
             "-o", "json")))["items"]
        if len(sandboxes) != 1:
            raise ValueError("Expected one native Knative workload sandbox")
        sandbox, = sandboxes
        if (sandbox["metadata"].get("uid") != proof["pod_uid"]
            or sandbox["metadata"].get("namespace") != self.namespace
            or _CID.fullmatch(sandbox["id"]) is None):
            raise ValueError("Knative workload sandbox Pod identity differs")
        pause = self.images["pause"][1]
        actual = json.loads(self.command(self.worker,
            ("sudo", "-n", "crictl", "inspectp", "-o", "json", sandbox["id"])))
        alias = pause.immutable_ref.split("/", 1)[0] + "/" + pause.local_name
        check_pause_container(actual, sandbox["id"], pause.immutable_ref, alias)
        actual_image = json.loads(self.command(self.worker,
            ("sudo", "-n", "crictl", "inspecti", "-o", "json", pause.immutable_ref)))
        check_cri_image(actual_image, pause.immutable_ref, pause.identity.config_digest)
        self.observe("pause", self.worker, actual_image["status"]["id"])

    def cleanup(self):
        """Attempt each independent removal only after rechecking its exact owned identity."""
        errors = []
        if self.publisher_create_attempted and self.publisher_id is None:
            errors.append("publisher create result uncertain; refusing to adopt by name")
        if self.namespace_create_attempted and self.namespace_uid is None:
            errors.append("namespace create result uncertain; refusing to adopt by name")
        if self.publisher_id:
            try:
                self.inspect_publisher()
                self.docker("rm", "--force", self.publisher_id)
            except Exception as error:  # pylint: disable=broad-except
                errors.append("publisher: " + str(error))
        if self.namespace_uid:
            try:
                namespace = self.get("namespace", self.namespace, namespace=False)
                self.owned(namespace, self.namespace, self.namespace_uid)
                self.kube("delete", "namespace", self.namespace, "--wait=true", "--timeout=120s",
                          timeout=150)
            except Exception as error:  # pylint: disable=broad-except
                errors.append("namespace: " + str(error))
        if self.docker_directory_created:
            try:
                self.command(self.endpoint, ("rmdir", "--", self.docker_directory))
            except Exception as error:  # pylint: disable=broad-except
                errors.append("publisher directory: " + str(error))
        return errors


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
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
        planned, guests, images = _scope(experiment, plan, deployment, staged, forwards)
        (directory / "benchmark").mkdir(mode=0o700)
        run = _Run(directory, experiment, plan, deployment, forwards, planned, guests, images)
        requested = resources.requested_record(run.options)
        requested["unit_policy"]["source"] = (
            "docs/reproduction_inventory.md: R01 Figure 7 and the selected Knative case")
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
                    fixture = protocol.load_fixture(Path(__file__).resolve().parents[3]
                        / "application/image_classification/src/assets/inputs.json")
                    measured = measurements.extract(
                        (directory / run.artifacts["publisher.stdout"]).read_bytes(),
                        fixture=fixture, run_id=run.token, publisher_id=run.endpoint.name,
                        count=run.options["count"],
                        frequency_hz=run.options["frequency_hz"], route=run.route,
                        host_header=run.host)
                    run.save("measurements.json", measured)
                    counts = {key: measured[key] for key in ("matched", "attempted")}
                    metrics = {"achieved_rate_hz": measured["achieved_rate_hz"],
                               "elapsed_ns": measured["elapsed_ns"]}
                    for key in ("round_trip_ns", "service_duration_ns"):
                        metrics[key + "_mean"] = sum(measured[key]) / len(measured[key])
                        metrics[key + "_max"] = max(measured[key])
                    if not set(_ARTIFACTS) <= set(run.artifacts):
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
    inputs.update(backend="knative", asset_manifest_sha256=protocol.MANIFEST_SHA256)
    evidence = BenchmarkExecution(contract.PROCEDURE, inputs, _ARTIFACTS,
        dict(run.artifacts) if run else {}, tuple(run.observed.values()) if run else (),
        tuple(run.placements.values()) if run else (), counts, metrics, status, detail,
        cleanup, cleanup_detail)
    if cause is not None or cleanup != "succeeded":
        raise BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Publish the same portable result contract after deployment teardown."""
    return publish_completion(completion, procedure_id=contract.PROCEDURE,
        expected_artifact_roles=_ARTIFACTS, missing_detail="Knative workload evidence is missing",
        label="Knative image classification")


RUNTIME = BenchmarkRuntime(contract.PROCEDURE, preflight, run_benchmark, finalize_result)
