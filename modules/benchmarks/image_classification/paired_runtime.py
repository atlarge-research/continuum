"""One explicitly paired publisher/subscriber on two endpoint Docker hosts."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import shlex
import time
from typing import TYPE_CHECKING

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.descriptor_discovery import ModuleKind
from input.configuration.runtime_receipt import canonical_json
from input.configuration.validation_utils import is_int
from modules.benchmarks import kernel_resources
from modules.benchmarks.execution import (
    BenchmarkExecution, BenchmarkFailure, capture,
    docker_image_matches, owned_docker_container_matches,
)
from modules.benchmarks.image_classification import resources, runtime
from modules.benchmarks.image_classification.measurements import extract
from resource_manager.owned_plan import ModuleInvocation

if TYPE_CHECKING:
    from infrastructure.registry_forwarding import RegistryForwards
    from modules.infrastructure.qemu.deployment_state import GuestBinding
    from modules.infrastructure.qemu.runtime import Deployment

# These private helpers belong to the same classification procedure. Keep its
# established admission and metric semantics rather than copying another parser.
# pylint: disable=protected-access,too-many-boolean-expressions


def worker_processes(options):
    """Keep the historical paired process count separate from its Docker CPU limit."""
    count = options.get('application_worker_processes',
                        max(1, int(options['application_worker_cpu'])))
    if type(count) is not int or count < 1:  # pylint: disable=unidiomatic-typecheck
        raise ValueError('Paired worker processes require a positive builtin integer')
    return count


def pair_assignments(workers, publishers, pairs):
    """Resolve disjoint explicit edges without guessing sorted publisher assignments."""
    workers, publishers = set(workers), set(publishers)
    if not 1 <= len(workers) <= 10 or len(workers) != len(publishers) or workers & publishers:
        raise ValueError("Paired classification requires one to ten disjoint endpoint pairs")
    assignments, used = {}, set()
    for first, second in pairs:
        edge = {first, second}
        if (len(edge) != 2 or edge & used or len(edge & workers) != 1
            or len(edge & publishers) != 1):
            raise ValueError("Expected disjoint subscriber/publisher endpoint pairs")
        worker, = edge & workers
        publisher, = edge & publishers
        assignments[worker] = publisher
        used.update(edge)
    if used != workers | publishers:
        raise ValueError("Explicit endpoint pairs must cover every participant")
    return tuple(sorted(assignments.items()))


def planned_pairs(experiment, plan):
    """Reject unsupported endpoint shapes before the normal coordinator deploys guests."""
    benchmark = experiment.benchmark
    if (benchmark is None or benchmark.descriptor.name != "image_classification"
        or plan.targets != experiment.run.targets or "benchmark" not in plan.targets):
        raise ValueError("Expected the selected paired classification benchmark")
    guests = experiment.infrastructure.resources
    ids = {vm.vm_id for vm in guests}
    if len(ids) != len(guests) or any(vm.tier != "endpoint" for vm in guests):
        raise ValueError("Paired classification requires distinct endpoints")
    workers = set(benchmark.assigned_vm_ids)
    if not workers < ids:
        raise ValueError("Paired classification assigns its subscriber endpoints")
    publishers = ids - workers
    pairs = experiment.infrastructure.network.endpoint_pairs
    groups = pair_assignments(workers, publishers,
                              ((pair.first_vm_id, pair.second_vm_id) for pair in pairs))
    if (len(experiment.software) != 1
        or experiment.software[0].descriptor.name != "endpoint_runtime"
        or set(experiment.software[0].assigned_vm_ids) != ids):
        raise ValueError("Paired classification requires endpoint_runtime on both endpoints")
    software, = (phase for phase in plan.phases if phase.phase == "software")
    if software.images:
        raise ValueError("Paired endpoint software must not declare orchestrator images")
    phase, = (phase for phase in plan.phases if phase.phase == "benchmark")
    entry, = phase.actions
    owner = f"benchmark.stage:{benchmark.id}"
    if (entry.owner.kind != ModuleKind.BENCHMARK or entry.owner.id != benchmark.id
        or entry.owner_type != "image_classification"
        or not isinstance(entry.action, ModuleInvocation)
        or entry.action.participant_capability != "capability.endpoint_runtime"
        or entry.action.vm_ids != tuple(sorted(ids))):
        raise ValueError("Expected the exact owned paired classification invocation")
    binding, = (binding for binding in experiment.capability_bindings
                if binding.consumer == entry.owner
                and binding.capability == "capability.endpoint_runtime")
    provider = experiment.software[0]
    if (len(binding.providers) != 1
        or binding.providers[0].kind != ModuleKind.SOFTWARE
        or binding.providers[0].id != provider.id
        or "capability.endpoint_runtime" not in provider.descriptor.provides):
        raise ValueError("Paired classification capability must cover both endpoints")
    declarations = {image.role: image for image in phase.images}
    if len(phase.images) != 2 or set(declarations) != {"publisher", "subscriber"}:
        raise ValueError("Expected exactly two paired classification image declarations")
    pins = benchmark.config.get("image_pins", {})
    for role, targets in (("subscriber", workers), ("publisher", publishers)):
        image = declarations[role]
        if (image.target_vm_ids != tuple(sorted(targets)) or image.owner != owner
            or image.platform != "linux/amd64" or role not in pins
            or image.source_ref != pins[role]["source_ref"]
            or image.expected_config_digest != pins[role]["config_digest"]):
            raise ValueError(f"Paired {role} declaration differs from its resolved inputs")
    options = {key: value for key, value in benchmark.config.items() if key != "image_pins"}
    resources.paired_allocations(options)
    if 'application_worker_processes' in options:
        count = worker_processes(options)
        if any(count > vm.spec.cores for vm in guests if vm.vm_id in workers):
            raise ValueError('Paired worker processes exceed a selected worker VM core count')
    if options["applications_per_worker"] != 1:
        raise ValueError("Paired classification requires one subscriber")
    return owner, groups, declarations, options


def planned_scope(experiment, plan):
    """Keep the original single-pair API and artifact contract."""
    owner, groups, declarations, options = planned_pairs(experiment, plan)
    if len(groups) != 1:
        raise ValueError("Expected a single explicit endpoint pair")
    worker, publisher = groups[0]
    return owner, worker, publisher, declarations, options


def expected_roles(publisher_id=None):
    """Require native Docker artifacts, independently of which files collection produced."""
    common = ("commands.jsonl", "resources.requested.json", "resources.runtime.json",
              "subscriber.readiness.stdout", "subscriber.readiness.stderr",
              "kernel_resources.json", "metrics.json", "samples.csv", "measurement.json")
    prefixes = ("subscriber",) if publisher_id is None else (
        "subscriber", f"publisher.{publisher_id}",
    )
    return (*common, *(f"{prefix}.{suffix}" for prefix in prefixes for suffix in (
        "image.json", "created.json", "inspect.json", "stdout", "stderr",
        "resources.json", "runtime-version.json",
    )))


@dataclass
class _Container:
    role: str
    guest: GuestBinding
    name: str
    environment: dict
    cid: str | None = None
    image_id: str | None = None
    attempted: bool = False
    verified: bool = False
    observed: bool = False

    @property
    def prefix(self):
        """Return the native component artifact prefix."""
        if self.role == "combined":
            return "combined"
        return "subscriber" if self.role == "subscriber" else f"publisher.{self.guest.vm_id}"


@dataclass
class _Run:
    directory: Path
    deployment: Deployment
    forwards: RegistryForwards
    images: dict
    options: dict
    containers: tuple
    artifacts: dict = field(default_factory=dict)
    observed_images: list = field(default_factory=list)
    placements: list = field(default_factory=list)
    status: str = "launch_failed"
    network_mode: str = "host"
    kernel_samples: dict = field(default_factory=dict)
    artifact_prefix: str = ""

    def allocation(self, container):
        """Keep the existing pair's exact role-specific resource encodings."""
        return resources.paired_allocations(self.options)[container.role]

    def sample_kernel(self, container):
        """Bracket one admitted Jammy Docker process with identity and kernel reads."""
        guest = container.guest
        sample = {'status': 'unobserved', 'vm_id': guest.vm_id, 'guest_uuid': guest.uuid}
        self.kernel_samples[container.prefix] = sample
        if getattr(self.deployment, 'guest_release', '20.04') != '22.04':
            sample.update(status='unsupported_cohort', detail='Requires explicit Jammy guest')
            return
        try:
            before = self.inspect(container, policy=True)
            sample['before_raw'] = canonical_json(before).decode()
            if before['State']['OOMKilled'] is not False:
                raise ValueError('Docker native OOM state is missing or reports a kill')
            if before['State']['Running'] is not True:
                state = before['State']
                if (state['Status'] != 'exited' or not is_int(state['ExitCode'])
                    or state['ExitCode'] != 0):
                    raise ValueError('Docker component exited unsuccessfully before observation')
                sample['detail'] = 'Finite component exited before kernel observation'
                return
            request = {'pid': before['State']['Pid'], 'container_id': container.cid,
                       'runtime': 'docker', 'pod_uid': None}
            sample['request'] = request
            arguments = kernel_resources.arguments(request)
            raw = self.command(guest, arguments)
            sample.update(collector_argv=list(arguments), collector_raw=raw.decode())
            proof = kernel_resources.verify(json.loads(raw), request, self.allocation(container))
            sample['proof'] = proof
            if proof['status'] != 'matches' or proof['usage']['memory_events']['oom_kill'] != 0:
                raise ValueError('Docker kernel policy is restricted or reports OOM kills')
            after = self.inspect(container, policy=True)
            sample['after_raw'] = canonical_json(after).decode()
            state = after['State']
            if state['OOMKilled'] is not False or (state['Running'] is False and (
                    not is_int(state['ExitCode']) or state['ExitCode'] != 0)):
                raise ValueError('Docker native completion reports OOM or an unsuccessful exit')
            first = runtime._kernel_identity(before, False)
            last = runtime._kernel_identity(after, False)
            if first != last:
                if (first[:-2] == last[:-2] and state['Running'] is False
                    and state['Status'] == 'exited' and is_int(state['Pid']) and state['Pid'] == 0):
                    sample['detail'] = 'Finite component exited before the closing identity read'
                    return
                raise ValueError('Docker container identity changed around kernel observation')
            sample['status'] = 'observed'
        except kernel_resources.ProcessDisappeared as error:
            sample.update(status='unobserved', detail=str(error))
        except BaseException as error:
            sample.update(status='failed', detail=str(error) or type(error).__name__)
            raise

    def kernel_summary(self):
        """Report each point without upgrading unsupported or incomplete observations."""
        samples = {container.prefix: self.kernel_samples.get(container.prefix) or {
            'status': 'unobserved' if getattr(self.deployment, 'guest_release', '20.04') == '22.04'
                      else 'unsupported_cohort',
            'vm_id': container.guest.vm_id, 'guest_uuid': container.guest.uuid,
            'detail': 'No admitted running process sampled'} for container in self.containers}
        return {'kind': 'ContinuumClassificationKernelSamples', 'schema_version': 1,
                'status': 'complete' if samples and all(row['status'] == 'observed'
                          for row in samples.values()) else 'incomplete',
                'samples': samples,
                'limits': 'Point observations only; no continuous/peak, physical-host '
                          'or exclusivity claim.'}

    def save(self, role, data):
        """Preserve one independently named artifact without replacement."""
        path = self.artifact_path(role)
        with (self.directory / path).open("xb") as stream:
            stream.write(data)
        self.artifacts[role] = path

    def artifact_path(self, role):
        """Use an independent directory for each explicit pair when grouped."""
        return f"benchmark/{self.artifact_prefix + '/' if self.artifact_prefix else ''}{role}"

    def command(self, guest, arguments, *, timeout=30, logs=None):
        """Capture a bounded command through the coordinator's pinned SSH identity."""
        argv = ["/usr/bin/ssh", *scoped_ssh_options(self.deployment.known_hosts),
                "-T", "-i", str(self.deployment.ssh_key), "--",
                f"{guest_login_name(guest.name)}@{guest.ip}", shlex.join(arguments)]
        status = None
        output, error = b"", b""
        try:
            status, output, error = capture(argv, None, timeout)
        except Exception as exc:
            error = str(exc).encode()
            raise
        finally:
            with (self.directory / self.artifact_path("commands.jsonl")).open("ab") as stream:
                stream.write(canonical_json({
                    "vm_id": guest.vm_id, "command": list(arguments), "exit_status": status,
                    "stderr_excerpt": error[:4096].decode(errors="replace"),
                }) + b"\n")
            self.artifacts["commands.jsonl"] = self.artifact_path("commands.jsonl")
        if logs:
            self.save(f"{logs}.stdout", output)
            self.save(f"{logs}.stderr", error)
        if status:
            raise RuntimeError(f"VM {guest.vm_id}: {' '.join(arguments[:3])} exited {status}")
        return output

    def docker(self, container, *arguments, **options):
        """Run Docker only on this component's admitted host."""
        return self.command(container.guest, ("docker", *arguments), **options)

    def labels(self, container):
        """Require the invocation, role and exact guest ownership labels."""
        return {"continuum.io/run": self.directory.name,
                "continuum.io/benchmark": "image-classification",
                "continuum.io/vm-id": str(container.guest.vm_id),
                "continuum.io/role": container.role}

    def inspect(self, container, *, policy=False):
        """Admit exact container identity before separately checking runtime policy."""
        raw = self.docker(container, "container", "inspect", container.cid)
        record, = json.loads(raw)
        image = self.images[container.role][1]
        if not owned_docker_container_matches(
            record, container.cid, container.name, self.labels(container),
            image.immutable_ref, container.image_id,
        ):
            raise ValueError(f"Refusing {container.role} whose exact image or ownership differs")
        container.verified = True
        if policy:
            allocation = self.allocation(container)
            observed = None
            failure = None
            try:
                observed = resources.docker_policy(record, allocation)
                host = record["HostConfig"]
                env = record["Config"]["Env"]
                if (host["NetworkMode"] != self.network_mode or host["RestartPolicy"]["Name"] != "no"
                    or host["Privileged"] is not False or host["Binds"] not in (None, [])
                    or record["Mounts"] or record["Config"]["Tty"] is not False
                    or record["RestartCount"] != 0
                    or any(f"{key}={value}" not in env
                           for key, value in container.environment.items())):
                    raise ValueError("Paired container execution policy differs")
            except (KeyError, TypeError, ValueError) as exc:
                failure = exc
            suffix = "resources.failed.json" if failure else "resources.json"
            role = f"{container.prefix}.{suffix}"
            if role not in self.artifacts:
                self.save(role, canonical_json({
                    "kind": "ContinuumClassificationRuntimeResources", "schema_version": 1,
                    "binding": {"vm_id": container.guest.vm_id, "guest_uuid": container.guest.uuid,
                                "container_id": container.cid, "image": image.immutable_ref},
                    "requested": allocation, "observed": observed,
                    "native_inspect": record, "runtime_configuration_verified": failure is None,
                    "detail": str(failure) if failure else None,
                    "kernel_cgroup_limits": "not_observed",
                }) + b"\n")
            if failure:
                raise failure
        return record

    def create(self, container):
        """Pull and verify the immutable image, then create a bounded owned container."""
        self.forwards.assert_live()
        image = self.images[container.role][1]
        reference = image.immutable_ref
        self.docker(container, "image", "pull", "--platform=linux/amd64", reference, timeout=180)
        raw = self.docker(container, "image", "inspect", reference)
        self.save(f"{container.prefix}.image.json", raw)
        record, = json.loads(raw)
        if not docker_image_matches(record, reference, image.identity.manifest_digest,
                                    image.identity.config_digest):
            raise ValueError(f"Paired {container.role} image differs from its staged identity")
        if record.get("Config", {}).get("Volumes"):
            raise ValueError("Paired image must not declare implicit volumes")
        container.image_id = record["Id"]
        if self.docker(container, "container", "ls", "--all", "--no-trunc",
                       f"--filter=name=^/{container.name}$", "--format={{.ID}}").strip():
            raise ValueError("Paired container name is already occupied")
        allocation = self.allocation(container)
        container.attempted = True
        raw = self.docker(
            container, "container", "create", "--pull=never", "--platform=linux/amd64",
            f"--network={self.network_mode}", "--restart=no", "--privileged=false",
            f"--name={container.name}",
            f"--cpus={allocation['cpu_millicores'] // 1000}."
            f"{allocation['cpu_millicores'] % 1000:03d}",
            f"--memory={allocation['memory_bytes']}",
            *(f"--label={key}={value}" for key, value in self.labels(container).items()),
            *(f"--env={key}={value}" for key, value in container.environment.items()), reference,
        )
        cid = raw.decode("ascii").strip()
        if not runtime._CONTAINER.fullmatch(cid):
            raise ValueError("Missing exact paired Docker container ID")
        container.cid = cid
        self.save(f"{container.prefix}.created.json",
                  canonical_json(self.inspect(container, policy=True)))

    def start(self, container):
        """Start the admitted container and retain its actual image and placement."""
        self.forwards.assert_live()
        self.inspect(container, policy=True)
        self.docker(container, "container", "start", container.cid)
        record = self.inspect(container, policy=True)
        if (record["State"]["Status"] not in {"running", "exited"}
            or not record["State"]["StartedAt"]
            or record["State"]["StartedAt"].startswith("0001-")):
            raise ValueError("Paired container did not start")
        declaration, image = self.images[container.role]
        self.observed_images.append({
            "role": container.role, "vm_id": container.guest.vm_id,
            "source_ref": declaration.source_ref, "staged_ref": image.immutable_ref,
            "manifest_digest": image.identity.manifest_digest,
            "config_digest": image.identity.config_digest, "observed_image_id": record["Image"],
        })
        self.placements.append({"role": container.role, "vm_id": container.guest.vm_id,
                                "guest_name": container.guest.name,
                                "runtime_node": runtime._hostname(container.guest)})
        container.observed = True

    def ready(self):
        """Require broker subscription and model readiness before publisher launch."""
        subscriber = self.containers[0]
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            self.forwards.assert_live()
            state = self.inspect(subscriber, policy=True)["State"]
            if state["Status"] != "running" or state["OOMKilled"] or state["Error"]:
                raise RuntimeError("Paired subscriber failed before readiness")
            raw = self.docker(subscriber, "container", "logs", "--timestamps", subscriber.cid)
            threads = worker_processes(self.options)
            if (b"Subscribed to topic" in raw
                and len(set(re.findall(rb"\[(ForkPoolWorker-[0-9]+)\] Preparations finished",
                                       raw))) >= threads):
                self.docker(subscriber, "container", "logs", "--timestamps", subscriber.cid,
                            logs="subscriber.readiness")
                return
            time.sleep(1)
        raise TimeoutError("Paired subscriber broker/model readiness timed out")

    def runtime_versions(self):
        """Preserve the native Docker version on every admitted component host."""
        versions = []
        for container in self.containers:
            raw = self.docker(container, "version", "--format={{json .}}")
            self.save(f"{container.prefix}.runtime-version.json", raw)
            versions.append({"role": container.role, "vm_id": container.guest.vm_id,
                             "version": json.loads(raw)})
        self.save("resources.runtime.json", canonical_json({
            "kind": "ContinuumClassificationResourceRuntimes", "schema_version": 1,
            "versions": versions, "evidence_scope": "runtime_configuration",
            "kernel_cgroup_limits": "not_observed",
        }))

    def prepare(self):
        """Create both owned components and make the subscriber ready."""
        subscriber, publisher = self.containers
        self.runtime_versions()
        probe = ("python3", "-c",
                 "import socket,sys; socket.create_connection((sys.argv[1],1883),4).close()")
        for source, target in ((subscriber, publisher), (publisher, subscriber)):
            self.command(source.guest, (*probe, target.guest.ip))
        for container in self.containers:
            self.create(container)
        self.start(subscriber)
        self.status = "readiness_timeout"
        self.ready()
        self.status = "execution_failed"

    def execute(self):
        """Run the two native components to finite successful completion."""
        self.prepare()
        _, publisher = self.containers
        self.start(publisher)
        for container in self.containers:
            self.sample_kernel(container)
        self.wait_complete()

    def wait_complete(self, deadline=None):
        """Require all admitted containers to finish successfully within one finite window."""
        if deadline is None:
            deadline = time.monotonic() + self.options["duration"] + 180
        while time.monotonic() < deadline:
            self.forwards.assert_live()
            states = [self.inspect(container, policy=True)["State"]
                      for container in self.containers]
            for state in states:
                if (state["OOMKilled"] or state["Error"]
                    or state["Status"] not in {"running", "exited"}
                    or state["Status"] == "exited" and (
                        isinstance(state["ExitCode"], bool)
                        or not isinstance(state["ExitCode"], int) or state["ExitCode"] != 0)):
                    raise RuntimeError("An owned paired container failed")
            if all(state["Status"] == "exited" for state in states):
                return
            time.sleep(1)
        raise TimeoutError("Paired publisher/subscriber completion timed out")

    def collect(self):
        """Collect each still-owned component independently before cleanup."""
        errors = []
        for container in self.containers:
            if container.cid is None:
                continue
            try:
                self.save(f"{container.prefix}.inspect.json",
                          canonical_json(self.inspect(container)))
                self.docker(container, "container", "logs", "--timestamps", container.cid,
                            logs=container.prefix)
            except Exception as exc:
                errors.append(str(exc))
        try:
            self.save('kernel_resources.json', canonical_json(self.kernel_summary()))
        except Exception as exc:
            errors.append(str(exc))
        return errors

    def cleanup_container(self, container):
        """Remove only the exact owned identity, including uncertain create outcomes."""
        if not container.attempted:
            return
        identity = container.cid
        filter_arg = f"id={identity}" if identity else f"name=^/{container.name}$"
        query = ("container", "ls", "--all", "--no-trunc", f"--filter={filter_arg}",
                 "--format={{.ID}}")
        ids = self.docker(container, *query).decode("ascii").splitlines()
        if not ids:
            if not container.verified:
                raise RuntimeError("Paired cleanup unverified after unconfirmed create")
            return
        cid, = ids
        if not runtime._CONTAINER.fullmatch(cid) or identity not in (None, cid):
            raise ValueError("Ambiguous paired container cleanup identity")
        container.cid = cid
        self.inspect(container)
        self.docker(container, "container", "rm", "-f", cid)
        if self.docker(container, *query).strip():
            raise RuntimeError("Owned paired container remains after removal")

    def cleanup(self):
        """Attempt both independent cleanups and retain every failure."""
        errors = []
        for container in reversed(self.containers):
            try:
                self.cleanup_container(container)
            except Exception as exc:
                errors.append(str(exc))
        return errors

    def measurement_components(self):
        """Bind raw Docker logs to each verified native component identity."""
        components = []
        for container in self.containers:
            artifact = f"{container.prefix}.stdout"
            images = [image for image in self.observed_images if image["role"] == container.role]
            if container.verified and len(images) == 1 and artifact in self.artifacts:
                components.append({"role": container.role, "vm_id": container.guest.vm_id,
                    "container_id": container.cid, "image": images[0],
                    "artifact": self.artifacts[artifact], "format": "docker",
                    "raw": (self.directory / self.artifacts[artifact]).read_bytes()})
        return components


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Execute the finite native Docker pair and preserve failures before owned cleanup."""
    # pylint: disable=too-many-locals
    if len(experiment.infrastructure.resources) > 2:
        from modules.benchmarks.image_classification import paired_group_runtime  # pylint: disable=import-outside-toplevel
        return paired_group_runtime.run_benchmark(
            experiment, plan, deployment, runner, staged, forwards, directory)
    del runner
    directory = Path(directory)
    run = None
    expected = expected_roles()
    status, detail, cause = "invalid_input", None, None
    cleanup, cleanup_detail = "not_started", None
    counts, metrics, options = {}, {}, {}
    try:
        if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            raise ValueError("Expected a fresh pilot invocation token")
        owner, worker, publisher, declarations, options = planned_scope(experiment, plan)
        expected = expected_roles(publisher)
        guests, images = runtime._bound_images(experiment, plan, deployment, staged, forwards,
                                               owner, declarations)
        (directory / "benchmark").mkdir(mode=0o700)
        containers = (
            _Container("subscriber", guests[worker], f"classification-{directory.name}-subscriber",
                       {"MQTT_LOCAL_IP": guests[worker].ip, "MQTT_LOGS": "True",
                        "CPU_THREADS": worker_processes(options),
                        "ENDPOINT_CONNECTED": 1}),
            _Container("publisher", guests[publisher],
                       f"classification-{directory.name}-{publisher}",
                       {"MQTT_LOCAL_IP": guests[publisher].ip, "MQTT_REMOTE_IP": guests[worker].ip,
                        "MQTT_LOGS": "True", "FREQUENCY": options["frequency"],
                        "DURATION": options["duration"]}),
        )
        run = _Run(directory, deployment, forwards, images, options, containers)
        run.save("resources.requested.json", canonical_json(resources.requested_record(options)))
        status = "execution_failed"
        run.execute()
        status = "missing_required_data"
    except BaseException as exc:
        cause, detail = exc, str(exc) or type(exc).__name__
        if run is not None:
            status = run.status
            if status == "readiness_timeout" and not isinstance(exc, TimeoutError):
                status = "execution_failed"
    finally:
        if run is not None:
            try:
                errors = run.collect()
                components = run.measurement_components()
                n = options["frequency"] * options["duration"]
                samples, metadata, optional = extract(
                    components, {"subscriber": n, f"publisher.{publisher}": n},
                    configured_demand={"frequency_hz_per_publisher": options["frequency"],
                                       "duration_seconds": options["duration"],
                                       "publisher_count": 1,
                                       "kind": "configured_nominal_demand_not_observed_offer_rate"},
                )
                run.save("samples.csv", samples)
                run.save("measurement.json", canonical_json(metadata))
                if cause is None:
                    if errors:
                        raise RuntimeError("; ".join(errors))
                    logs = {
                        container.role: (directory / run.artifacts[f"{container.prefix}.stdout"])
                        .read_text(encoding="utf-8").splitlines() for container in run.containers
                    }
                    counts, metrics = runtime._metrics(
                        logs["subscriber"], {publisher: logs["publisher"]}, n,
                    )
                    metrics.update(optional)
                    run.save("metrics.json", canonical_json({"counts": counts, "metrics": metrics}))
                    if set(run.artifacts) != set(expected):
                        raise ValueError("Missing required paired classification artifacts")
                    status = "succeeded"
            except Exception as exc:
                if cause is None:
                    cause, detail = exc, str(exc) or type(exc).__name__
            finally:
                errors = run.cleanup()
                cleanup = "failed" if errors else "succeeded"
                cleanup_detail = "; ".join(errors) or None
    evidence = BenchmarkExecution(
        "image_classification", options, expected, dict(run.artifacts) if run else {},
        tuple(run.observed_images) if run else (), tuple(run.placements) if run else (),
        counts, metrics, status, detail, cleanup, cleanup_detail,
    )
    if cause is not None or cleanup != "succeeded":
        raise BenchmarkFailure(evidence) from cause
    return evidence
