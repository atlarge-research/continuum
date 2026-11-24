"""Execute one finite pinned ordinary workload on its exact admitted endpoint."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from ipaddress import IPv4Address
import json
import math
from pathlib import Path
import re
import shlex
import time
from typing import TYPE_CHECKING

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.image_requirements import ImageDeclaration, verified_image_ref
from input.configuration.runtime_receipt import canonical_json
from input.configuration.validation_utils import is_int
from modules.benchmarks.execution import (
    BenchmarkExecution,
    BenchmarkFailure,
    capture as _capture,
    docker_image_matches,
    owned_docker_container_matches,
    publish_completion,
)
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.runtime_dispatch import BenchmarkRuntime
from resource_manager.owned_plan import ModuleInvocation

if TYPE_CHECKING:
    from infrastructure.pinned_image_registry import StagedImage
    from infrastructure.registry_forwarding import RegistryForwards
    from modules.infrastructure.qemu.runtime import Deployment


_CONTAINER = re.compile(r"[0-9a-f]{64}")
_ARTIFACTS = (
    "commands.jsonl", "workload.image.json", "workload.created.json", "workload.final.json",
    "workload.stdout", "workload.stderr", "measurements.json",
)

# Each invocation gets an empty CLI configuration and a fixed local daemon socket.
# Docker contexts, inherited credentials and host environment cannot select a daemon.
_DOCKER_HELPER = r'''
import json
import os
import subprocess
import sys
import tempfile

request = json.loads(sys.argv[1])
with tempfile.TemporaryDirectory(prefix="continuum-docker-", dir="/tmp") as private:
    os.chmod(private, 0o700)
    command = [
        "/usr/bin/docker", "--host=unix:///var/run/docker.sock", "--config", private,
        *request["arguments"],
    ]
    environment = {"PATH": "/usr/bin:/bin", "HOME": private, "DOCKER_CONFIG": private}
    try:
        result = subprocess.run(command, env=environment, timeout=request["timeout"], check=False)
        status = result.returncode
    except subprocess.TimeoutExpired:
        print("Scoped Docker command timed out", file=sys.stderr)
        status = 124
sys.exit(status)
'''


@dataclass(frozen=True)
class _Scope:
    guest: GuestBinding
    declaration: ImageDeclaration
    image: StagedImage
    argv: tuple[str, ...]
    timeout: int
    options: dict


def _planned_scope(experiment, plan):
    benchmark = experiment.benchmark
    if (benchmark is None or benchmark.descriptor.name != "ordinary_workload"
        or "benchmark" not in plan.targets or plan.targets != experiment.run.targets):
        raise ValueError("Expected the selected ordinary workload benchmark")
    phase, = (phase for phase in plan.phases if phase.phase == "benchmark")
    entry, = phase.actions
    vm_id, = benchmark.assigned_vm_ids
    resource, = (resource for resource in experiment.infrastructure.resources
                 if resource.vm_id == vm_id)
    if not all((
        resource.tier == "endpoint",
        entry.owner.kind == ModuleKind.BENCHMARK, entry.owner.id == benchmark.id,
        entry.owner_type == "ordinary_workload", entry.action == ModuleInvocation((vm_id,)),
    )):
        raise ValueError("Ordinary workload action differs from its exact endpoint assignment")
    # Capability admission is part of resolution. Confirm it covers this same endpoint.
    identity = entry.owner
    providers = {module.id: module for module in experiment.software}
    bindings = [binding for binding in experiment.capability_bindings
                if binding.consumer == identity
                and binding.capability == "capability.endpoint_runtime"]
    binding, = bindings
    if not any(
        provider.kind == ModuleKind.SOFTWARE and provider.id in providers
        and vm_id in providers[provider.id].assigned_vm_ids
        and "capability.endpoint_runtime" in providers[provider.id].descriptor.provides
        for provider in binding.providers
    ):
        raise ValueError("Endpoint runtime capability does not cover the assigned guest")
    declaration, = phase.images
    owner = f"benchmark.stage:{benchmark.id}"
    pin = benchmark.config["image_pins"]["workload"]
    if not all((
        declaration.owner == owner, declaration.role == "workload",
        declaration.target_vm_ids == (vm_id,), declaration.platform == "linux/amd64",
        declaration.source_ref == pin["source_ref"],
        declaration.expected_config_digest == pin["config_digest"],
    )):
        raise ValueError("Ordinary workload image declaration differs from its resolved inputs")
    options = {
        "argv": list(benchmark.config["argv"]),
        "timeout_seconds": benchmark.config["timeout_seconds"],
        "image_pins": {"workload": dict(pin)},
    }
    return vm_id, declaration, options


def preflight(prepared):
    """Check this procedure's prepared plan before infrastructure or image effects."""
    _planned_scope(prepared.experiment, prepared.plan)


def _scope(experiment, plan, deployment, staged, forwards):
    vm_id, declaration, options = _planned_scope(experiment, plan)
    guests = {guest.vm_id: guest for guest in deployment.bindings}
    if (len(guests) != len(deployment.bindings)
        or set(guests) != {resource.vm_id for resource in experiment.infrastructure.resources}
        or not all(isinstance(guest, GuestBinding) for guest in guests.values())):
        raise ValueError("Expected exact admitted deployment guest bindings")
    guest = guests[vm_id]
    if str(IPv4Address(guest.ip)) != guest.ip:
        raise ValueError("Invalid admitted ordinary workload guest address")
    if sum(forwarded == guest for forwarded in forwards.guests) != 1:
        raise ValueError("Verified registry forwards do not cover the exact assigned guest")
    owner = declaration.owner
    phase, = (phase for phase in plan.phases if phase.phase == "benchmark")
    image, = (image for image in staged if (owner, "workload") in image.bindings)
    refs = {image.local_name: image.immutable_ref for image in staged}
    ref = verified_image_ref(
        phase.images, refs, forwards.registry.guest_authority, owner, "workload",
        mapped_repository=forwards.registry.destination(declaration),
    )
    if (image.immutable_ref != ref or image.identity.platform != "linux/amd64"
        or image.identity.manifest_digest != declaration.source_digest
        or image.identity.config_digest != declaration.expected_config_digest):
        raise ValueError("Staged ordinary workload identity differs from the authenticated source")
    return _Scope(guest, declaration, image, tuple(options["argv"]),
                  options["timeout_seconds"], options)


def _timestamp_ns(value):
    match = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
                         r"(?:\.([0-9]{1,9}))?Z", value)
    if match is None:
        raise ValueError("Missing or invalid Docker workload timestamp")
    stamp = datetime.strptime(match[1], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    if stamp.year < 1970:
        raise ValueError("Docker workload timestamp predates the measurement epoch")
    return int(stamp.timestamp()) * 10**9 + int((match[2] or "").ljust(9, "0"))


@dataclass
class _Run:
    directory: Path
    scope: _Scope
    deployment: Deployment
    forwards: RegistryForwards
    artifacts: dict = field(default_factory=dict)
    cid: str | None = None
    image_id: str | None = None
    attempted: bool = False
    verified: bool = False
    start_attempt: float | None = None
    start_observed: float | None = None
    completion_observed: float | None = None
    final: dict | None = None
    image_observed: bool = False
    stream_sizes: dict = field(default_factory=dict)

    @property
    def name(self):
        """Return the container name reserved to this run and assigned VM."""
        return f"ordinary-{self.directory.name}-{self.scope.guest.vm_id}"

    @property
    def labels(self):
        """Return the exact ownership labels required for every container observation."""
        return {
            "continuum.io/run": self.directory.name, "continuum.io/benchmark": "ordinary_workload",
            "continuum.io/vm-id": str(self.scope.guest.vm_id),
        }

    def save(self, role, contents):
        """Capture one raw artifact without overwriting earlier evidence."""
        path = f"benchmark/{role}"
        with (self.directory / path).open("xb") as output:
            output.write(contents)
        self.artifacts[role] = path

    def docker(self, *arguments, timeout=30, logs=False):
        """Execute Docker through the admitted guest identity and isolated local CLI."""
        remote = shlex.join([
            "/usr/bin/python3", "-c", _DOCKER_HELPER,
            json.dumps({"arguments": list(arguments), "timeout": timeout}),
        ])
        guest = self.scope.guest
        command = [
            "/usr/bin/ssh", *scoped_ssh_options(self.deployment.known_hosts),
            "-T", "-i", str(self.deployment.ssh_key), "--",
            f"{guest_login_name(guest.name)}@{guest.ip}", remote,
        ]
        try:
            status, output, error = _capture(command, None, timeout + 5)
        except Exception as exc:
            self.diagnostic(arguments, None, str(exc).encode())
            raise
        self.diagnostic(arguments, status, error)
        if logs:
            self.save("workload.stdout", output)
            self.save("workload.stderr", error)
            self.stream_sizes = {"workload.stdout_bytes": len(output),
                                 "workload.stderr_bytes": len(error)}
        if status:
            raise RuntimeError(f"Owned Docker {' '.join(arguments[:2])} exited {status}")
        return output

    def diagnostic(self, arguments, status, error):
        """Keep a bounded command diagnostic alongside the raw workload streams."""
        path = "benchmark/commands.jsonl"
        with (self.directory / path).open("ab") as output:
            output.write(canonical_json({
                "vm_id": self.scope.guest.vm_id, "command": list(arguments[:2]),
                "exit_status": status, "stderr_excerpt": error[:4096].decode(errors="replace"),
            }) + b"\n")
        self.artifacts["commands.jsonl"] = path

    def inspect(self, timeout=30):
        """Verify exact ownership, immutable image and ordinary container settings."""
        record, = json.loads(self.docker("container", "inspect", self.cid, timeout=timeout))
        if not owned_docker_container_matches(
            record, self.cid, self.name, self.labels, self.scope.image.immutable_ref, self.image_id,
        ):
            raise ValueError("Owned workload container identity differs from the admitted image")
        config, host = record["Config"], record["HostConfig"]
        if not all((
            config["Entrypoint"] == [self.scope.argv[0]],
            (config["Cmd"] or []) == list(self.scope.argv[1:]), config["Tty"] is False,
            host["NetworkMode"] == "none", host["RestartPolicy"]["Name"] == "no",
            host["Privileged"] is False, host["Binds"] in (None, []), record["Mounts"] == [],
        )):
            raise ValueError("Owned workload container execution policy differs")
        self.verified = True
        return record

    def create(self):
        """Verify the local image and create one scoped container without starting it."""
        self.forwards.assert_live()
        image = self.scope.image
        ref = image.immutable_ref
        self.docker("image", "pull", "--platform=linux/amd64", ref, timeout=180)
        raw = self.docker("image", "inspect", ref)
        record, = json.loads(raw)
        self.save("workload.image.json", raw)
        if not docker_image_matches(
            record, ref, image.identity.manifest_digest, image.identity.config_digest,
        ):
            raise ValueError("Local workload image differs from its verified identity")
        if record["Config"].get("Volumes"):
            raise ValueError("Ordinary workload image declares volumes")
        self.image_id = record["Id"]
        self.attempted = True
        raw = self.docker(
            "container", "create", "--pull=never", "--platform=linux/amd64",
            f"--name={self.name}", "--network=none", "--restart=no",
            "--privileged=false", f"--entrypoint={self.scope.argv[0]}",
            *(f"--label={key}={value}" for key, value in self.labels.items()),
            ref, *self.scope.argv[1:],
        )
        cid = raw.decode("ascii").strip()
        if not _CONTAINER.fullmatch(cid):
            raise ValueError("Missing exact ordinary workload container ID")
        self.cid = cid
        self.save("workload.created.json", canonical_json(self.inspect()))

    def execute(self):
        """Start the verified container and wait for its finite successful completion."""
        self.forwards.assert_live()
        self.inspect()
        self.start_attempt = time.monotonic()
        deadline = self.start_attempt + self.scope.timeout
        self.docker("container", "start", self.cid, timeout=min(30, self.scope.timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Ordinary workload completion timed out")
            record = self.inspect(timeout=min(30, remaining))
            state = record["State"]
            if state["StartedAt"] and not state["StartedAt"].startswith("0001-"):
                _timestamp_ns(state["StartedAt"])
                if self.start_observed is None:
                    self.start_observed = time.monotonic()
                self.image_observed = True
            if state["Status"] == "exited":
                self.completion_observed = time.monotonic()
                self.final = record
                if (self.start_observed is None or not is_int(state["ExitCode"])
                    or state["ExitCode"] != 0 or state["OOMKilled"] or state["Error"]):
                    raise RuntimeError(f"Ordinary workload exit failed ({state['ExitCode']})")
                return
            if state["Status"] not in ("created", "running") or state["Error"]:
                raise RuntimeError("Owned ordinary workload is not running")
            time.sleep(min(0.25, remaining))

    def collect(self):
        """Capture available exact-container evidence before attempting cleanup."""
        if self.cid is None:
            return
        record = self.inspect()
        self.save("workload.final.json", canonical_json(record))
        if self.final is not None and record["State"] != self.final["State"]:
            raise ValueError("Owned workload execution state changed before evidence capture")
        self.docker("container", "logs", self.cid, logs=True)

    def measurements(self):
        """Record observed Docker and controller timings with unavailable fields labelled."""
        state = self.final["State"]
        start, finish = _timestamp_ns(state["StartedAt"]), _timestamp_ns(state["FinishedAt"])
        if finish < start:
            raise ValueError("Docker completion precedes workload start")
        metrics = {
            "workload.runtime_seconds": (finish - start) / 10**9,
            "controller.start_observation_seconds": self.start_observed - self.start_attempt,
            "controller.completion_observation_seconds":
                self.completion_observed - self.start_attempt,
        }
        if not all(math.isfinite(value) and value >= 0 for value in metrics.values()):
            raise ValueError("Missing finite ordinary workload timings")
        data = {
            "runtime": {
                "status": "available", "source": "docker.container.inspect.State",
                "scope": "owned container lifetime", "unit": "seconds",
                "started_at": state["StartedAt"], "finished_at": state["FinishedAt"],
                "value": metrics["workload.runtime_seconds"],
            },
            "controller": {
                "source": "controller monotonic clock",
                "scope": "start request through observation",
                "unit": "seconds", "values": {
                    key: value for key, value in metrics.items() if key.startswith("controller.")
                },
            },
            "readiness": {
                "status": "unavailable", "reason": "finite executable has no readiness probe",
            },
            "cpu": {
                "status": "unavailable", "source": None, "unit": "cpu_seconds",
                "scope": "owned container", "sampling_window": None,
                "reason": "no attributable CPU sampling window",
            },
            "memory": {
                "status": "unavailable", "source": None, "unit": "bytes",
                "scope": "owned container", "sampling_window": None,
                "reason": "no attributable memory sampling window",
            },
        }
        self.save("measurements.json", canonical_json(data))
        return metrics

    def cleanup(self):
        """Remove only an exactly verified owned container and retain ambiguous absence."""
        if not self.attempted:
            return
        query = ("container", "ls", "--all", "--no-trunc",
                 f"--filter=id={self.cid}" if self.cid else f"--filter=name=^/{self.name}$",
                 "--format={{.ID}}")
        identities = self.docker(*query).decode("ascii").splitlines()
        if not identities:
            if not self.verified:
                raise RuntimeError(
                    f"Container {self.name} cleanup unverified after ambiguous create"
                )
            return
        cid, = identities
        if not _CONTAINER.fullmatch(cid) or self.cid not in (None, cid):
            raise ValueError("Ordinary workload cleanup identity is ambiguous")
        self.cid = cid
        self.inspect()
        self.docker("container", "rm", "--force", cid)
        if self.docker(*query).strip():
            raise RuntimeError("Owned ordinary workload container remains after removal")


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Execute and clean one exact finite workload, raising with evidence on any failure."""
    del runner
    directory = Path(directory)
    run = None
    status, detail, cause = "invalid_input", None, None
    cleanup, cleanup_detail = "not_started", None
    metrics = {}
    counts = {"workload.planned": 1, "workload.started": 0, "workload.completed": 0}
    try:
        if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            raise ValueError("Expected a fresh pilot invocation token")
        scope = _scope(experiment, plan, deployment, staged, forwards)
        (directory / "benchmark").mkdir(mode=0o700)
        run = _Run(directory, scope, deployment, forwards)
        status = "launch_failed"
        run.create()
        status = "execution_failed"
        run.execute()
        status = "missing_required_data"
    except BaseException as exc:
        cause, detail = exc, str(exc) or type(exc).__name__
    finally:
        if run is not None:
            try:
                run.collect()
                if cause is None:
                    metrics = run.measurements()
                    if set(run.artifacts) != set(_ARTIFACTS):
                        raise ValueError("Missing required ordinary workload artifacts")
                    status = "succeeded"
            except Exception as exc:
                if cause is None:
                    cause, detail = exc, str(exc) or type(exc).__name__
            finally:
                try:
                    run.cleanup()
                    cleanup = "succeeded"
                except Exception as exc:
                    cleanup, cleanup_detail = "failed", str(exc) or type(exc).__name__
    images, placements = (), ()
    if run is not None and run.image_observed:
        counts["workload.started"] = 1
        if (run.final is not None and run.final["State"]["ExitCode"] == 0
            and not run.final["State"]["OOMKilled"] and not run.final["State"]["Error"]):
            counts["workload.completed"] = 1
        image = run.scope.image
        guest = run.scope.guest
        images = ({
            "role": "workload", "vm_id": guest.vm_id,
            "source_ref": run.scope.declaration.source_ref, "staged_ref": image.immutable_ref,
            "manifest_digest": image.identity.manifest_digest,
            "config_digest": image.identity.config_digest, "observed_image_id": run.image_id,
        },)
        placements = ({"role": "workload", "vm_id": guest.vm_id, "guest_name": guest.name,
                       "runtime_node": guest.name.replace("_", "")},)
    if run is not None:
        counts.update(run.stream_sizes)
        if (run.final is not None and is_int(run.final["State"]["ExitCode"])
            and run.final["State"]["ExitCode"] >= 0):
            counts["workload.exit_code"] = run.final["State"]["ExitCode"]
    evidence = BenchmarkExecution(
        "ordinary_workload", run.scope.options if run else {}, _ARTIFACTS,
        dict(run.artifacts) if run else {}, images, placements, counts, metrics,
        status, detail, cleanup, cleanup_detail,
    )
    if cause is not None or cleanup != "succeeded":
        raise BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Publish the ordinary result after deployment teardown using this procedure's fallback."""
    return publish_completion(
        completion, procedure_id="ordinary_workload", expected_artifact_roles=_ARTIFACTS,
        missing_detail="Ordinary workload evidence is missing", label="Ordinary workload",
    )


RUNTIME = BenchmarkRuntime("ordinary_workload", preflight, run_benchmark, finalize_result)
