"""Coordinate the first canonical local QEMU, Kubernetes and image pilot."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
from ipaddress import IPv4Address
import json
import logging
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from uuid import uuid4

from infrastructure.ansible import AnsibleRunner, scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name, tier_from_base_name
from infrastructure.owned_registry import (
    owned_registry,
    preflight_owned_registry,
    validate_registry_invocation,
)
from infrastructure.pinned_image_registry import (
    RegctlTransport,
    preflight_pinned_images,
    require_cold_blob_budget,
    stage_pinned_images,
)
from infrastructure.qemu.qemu import BaseRecipe
from infrastructure.registry_forwarding import registry_forwards
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_experiment import Phase
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from input.configuration.validation_utils import is_int
from modules.infrastructure.qemu import runtime as qemu_runtime
from modules.infrastructure.qemu.deployment_state import (
    advance_state,
    record_infrastructure,
    write_state,
)
from modules.software.kubernetes.runtime_assets import FLANNEL_MANIFEST_SHA256
from modules.software.phase_execution import execute_software
from resource_manager.owned_plan import ModuleInvocation

_ADMISSION_LIMIT = 64 * 1024
_PHASES = ("infrastructure", "software", "benchmark")
_BASE_PLAYBOOKS = {
    "kubernetes": "playbooks/resource_manager/k8s_base_install.yml",
    "endpoint_runtime": "playbooks/resource_manager/endpoint_base_install.yml",
}
_BASE_GROUPS = {"cloud": "base_cloud", "endpoint": "base_endpoint"}


@dataclass(frozen=True)
class PilotAdmission:
    """Immutable, host-bound inputs for an operator-admitted pilot allocation."""

    uid: int
    machine_id: str
    python: Path
    base_path: Path
    evidence_root: Path
    bridge: str
    gateway: str
    reserved_ips: tuple[str, ...]
    libvirt_uid: int
    registry_port: int
    max_declared_blob_bytes: int
    regctl: Path
    flannel_manifest: Path


class PilotCleanupFailure(RuntimeError):
    """Multiple cleanup failures retained with their resource names."""

    def __init__(self, failures: tuple[tuple[str, BaseException], ...]):
        self.failures = failures
        resources = ", ".join(name for name, _error in failures)
        super().__init__(f"pilot teardown failed for: {resources}")


@dataclass(frozen=True)
class PilotCompletion:
    """Finalizer input after cleanup, carrying the last confirmed durable phase."""

    run_id: str
    directory: Path
    lock_sha256: str
    phase_completed: Phase | None
    benchmark: object
    cleanup: str
    primary_failure: BaseException | None
    cleanup_failures: tuple[tuple[str, BaseException], ...]
    uncertain_resources: tuple[str, ...]

    @property
    def teardown_failure(self) -> BaseException | None:
        """Return independent cleanup errors without discarding their original causes."""
        if len(self.cleanup_failures) == 1:
            return self.cleanup_failures[0][1]
        if self.cleanup_failures:
            return PilotCleanupFailure(self.cleanup_failures)
        return None


@dataclass
class _Progress:
    phase: Phase | None = None
    benchmark: object = None
    primary: BaseException | None = None
    deployment_entered: bool = False
    cleanup_failures: list[tuple[str, BaseException]] = field(default_factory=list)
    uncertain_resources: list[str] = field(default_factory=list)


def _exit_owned(manager, name, progress):
    try:
        manager.__exit__(None, None, None)
    except BaseException as exc:
        progress.cleanup_failures.append((name, exc))


def _enter_owned(stack, manager, name, progress):
    try:
        resource = manager.__enter__()
    except BaseException:
        progress.uncertain_resources.append(name)
        raise
    # Each owner sees a normal exit, so it must report its own cleanup failure.
    stack.callback(_exit_owned, manager, name, progress)
    return resource


def _strict_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate admission key {key!r}")
        result[key] = value
    return result


def _canonical_path(value, label) -> Path:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(f"admission {label} requires a canonical absolute path")
    path = Path(value)
    if not path.is_absolute() or str(path) != value or path.resolve(strict=True) != path:
        raise ValueError(f"admission {label} requires a canonical absolute path")
    return path


def _ipv4(value) -> str:
    if not isinstance(value, str) or str(IPv4Address(value)) != value:
        raise ValueError("pilot network admission requires canonical IPv4 addresses")
    return value


def _validate_host(admission: PilotAdmission) -> None:
    current_machine_id = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    if (
        admission.uid <= 0 or admission.uid != os.geteuid()
        or admission.machine_id != current_machine_id
    ):
        raise ValueError("pilot admission belongs to a different machine or numeric UID")
    if sys.version_info[:2] != (3, 12) or Path(sys.executable).resolve() != admission.python:
        raise ValueError("pilot admission requires the exact admitted Python 3.12 launcher")


def _trusted_ancestors(path: Path) -> None:
    for ancestor in (path, *path.parents):
        info = ancestor.stat()
        if info.st_uid not in {0, os.geteuid()} or (
            info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        ):
            raise ValueError(f"pilot path has an untrusted ancestor: {ancestor}")


def load_admission(path: Path) -> PilotAdmission:
    """Read one owner-private JSON receipt without following its final symlink."""
    path = Path(path)
    if not path.is_absolute() or path.parent.resolve(strict=True) != path.parent:
        raise ValueError("pilot admission requires a canonical absolute receipt path")
    _trusted_ancestors(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError("pilot admission must be an owner-private regular file")
        raw = stream.read(_ADMISSION_LIMIT + 1)
    if len(raw) > _ADMISSION_LIMIT:
        raise ValueError("pilot admission exceeds the receipt size limit")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_pairs)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"invalid pilot admission JSON: {exc}") from exc
    path_keys = ("python", "base_path", "evidence_root", "regctl", "flannel_manifest")
    number_keys = ("uid", "libvirt_uid", "registry_port", "max_declared_blob_bytes")
    required = set(path_keys + number_keys + ("machine_id", "bridge", "gateway", "reserved_ips"))
    if (
        not isinstance(payload, dict)
        or set(payload) != required | {"kind", "schema_version"}
        or payload["kind"] != "ContinuumPilotAdmission"
        or not is_int(payload["schema_version"]) or payload["schema_version"] != 1
    ):
        raise ValueError("unexpected pilot admission schema or fields")
    if (
        any(not is_int(payload[key]) or payload[key] <= 0 for key in number_keys)
        or not 1024 <= payload["registry_port"] <= 65535
        or not isinstance(payload["machine_id"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", payload["machine_id"])
        or not isinstance(payload["bridge"], str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", payload["bridge"])
    ):
        raise ValueError("invalid pilot machine, network or resource admission")
    reserved = payload["reserved_ips"]
    if not isinstance(reserved, list) or not reserved:
        raise ValueError("pilot admission requires the exact reserved IPv4 set")
    addresses = tuple(sorted(_ipv4(address) for address in reserved))
    gateway = _ipv4(payload["gateway"])
    if len(addresses) != len(set(addresses)) or gateway in addresses:
        raise ValueError("pilot reserved IPv4 addresses must be distinct from the gateway")
    paths = {key: _canonical_path(payload[key], key) for key in path_keys}
    admission = PilotAdmission(
        **paths, **{key: payload[key] for key in number_keys},
        machine_id=payload["machine_id"], bridge=payload["bridge"], gateway=gateway,
        reserved_ips=addresses,
    )
    _validate_host(admission)
    base, evidence = admission.base_path, admission.evidence_root
    if (
        not base.is_dir() or base.stat().st_uid != admission.uid
        or base.stat().st_mode & 0o022 or any(base.iterdir())
        or not evidence.is_dir() or evidence.stat().st_uid != admission.uid
        or stat.S_IMODE(evidence.stat().st_mode) != 0o700
        or evidence == base or evidence in base.parents or base in evidence.parents
    ):
        raise ValueError(
            "pilot requires an empty owned QEMU directory and separate private evidence"
        )
    _trusted_ancestors(base)
    _trusted_ancestors(evidence)
    if any(not paths[key].is_file() for key in ("python", "regctl", "flannel_manifest")):
        raise ValueError("pilot launcher and artifact admissions must name regular files")
    return admission


def _read_flannel(path: Path) -> bytes:
    with path.open("rb") as stream:
        contents = stream.read(1024 * 1024)
    if hashlib.sha256(contents).hexdigest() != FLANNEL_MANIFEST_SHA256:
        raise ValueError("pilot Flannel manifest differs from the exact release hash")
    return contents


def _validate_pilot(experiment, prepared, admission):
    options = experiment.provider.config
    if (
        experiment.run.targets != _PHASES or experiment.run.prepare_for_resume
        or experiment.run.required_prior_phase is not None
        or experiment.provider.descriptor.name != "qemu"
        or options["cpu_pin"] or options["external_physical_machines"] or options["netperf"]
        or experiment.infrastructure.network.emulation or not options["delete_on_exit"]
        or Path(options["base_path"]) != admission.base_path
    ):
        raise ValueError("pilot requires admitted fresh local QEMU with teardown")
    if (
        sorted(module.descriptor.name for module in experiment.software) != sorted(_BASE_PLAYBOOKS)
        or experiment.benchmark is None
        or experiment.benchmark.descriptor.name != "image_classification"
    ):
        raise ValueError(
            "pilot requires stock Kubernetes, endpoint runtime and image classification"
        )
    _, software, benchmark = prepared.plan.phases
    _validate_classification_scope(experiment, benchmark)
    if len(software.images) != 9 or len(benchmark.images) != 2:
        raise ValueError("pilot requires exact stock, Flannel and benchmark image pins")


def _validate_classification_scope(experiment, phase):
    resources = experiment.infrastructure.resources
    controllers = {
        vm.vm_id for vm in resources if vm.tier == "cloud" and vm.tags.get("role") == "controller"
    }
    workers = {
        vm.vm_id for vm in resources if vm.tier == "cloud" and vm.tags.get("role") == "worker"
    }
    endpoints = {vm.vm_id for vm in resources if vm.tier == "endpoint"}
    if len(resources) != 4 or tuple(map(len, (controllers, workers, endpoints))) != (1, 1, 2):
        raise ValueError("pilot requires one controller, one worker and two endpoints")
    assignments = {
        module.descriptor.name: set(module.assigned_vm_ids) for module in experiment.software
    }
    if assignments != {"kubernetes": controllers | workers, "endpoint_runtime": endpoints}:
        raise ValueError("pilot software must own the exact cloud and endpoint assignments")

    benchmark = experiment.benchmark
    assigned = set(benchmark.assigned_vm_ids)
    entry, = phase.actions
    images = {image.role: set(image.target_vm_ids) for image in phase.images}
    if (
        not workers <= assigned <= controllers | workers
        or benchmark.config["applications_per_worker"] != 1
        or entry.owner.id != benchmark.id or not isinstance(entry.action, ModuleInvocation)
        or entry.action.participant_capability != "capability.endpoint_runtime"
        or set(entry.action.vm_ids) != assigned | endpoints
        or images != {"subscriber": workers, "publisher": endpoints}
    ):
        raise ValueError("pilot classification targets differ from the qualified assignments")


def _base_recipes(experiment, admission):
    authority = f"127.0.0.1:{admission.registry_port}"
    return {
        module.id: BaseRecipe(
            (_BASE_PLAYBOOKS[module.descriptor.name],),
            {
                "registry_ip": authority,
                "continuum_k8s_package_version": qemu_runtime.STOCK_K8S_PACKAGE_VERSION,
            } if module.descriptor.name == "kubernetes" else {},
        )
        for module in experiment.software
    }


def _base_installer(launch, invocation_dir):
    """Bind the callback to the launch's exact authenticated base slots and recipes."""
    def install(owner, name, ip, recipe):
        if (
            owner is not launch.owner or name not in owner.base_names
            or owner.base_ips[owner.base_names.index(name)] != ip
            or launch.config["qemu_base_recipes"].get(name) is not recipe
            or any(key.startswith("ansible_") for key in recipe.variables)
        ):
            raise ValueError("base installer received an unadmitted base slot or variables")
        tier = tier_from_base_name(name)
        group = _BASE_GROUPS.get(tier)
        expected = _BASE_PLAYBOOKS.get("kubernetes" if tier == "cloud" else "endpoint_runtime")
        if group is None or recipe.playbooks != (expected,):
            raise ValueError("base installer requires one reviewed software recipe")
        inventory = {"all": {
            "vars": dict(recipe.variables),
            "children": {group: {"hosts": {"vm_1": {
                "ansible_host": ip, "ansible_user": guest_login_name(name),
                "ansible_ssh_private_key_file": launch.config["ssh_key"],
            }}}},
        }}
        with tempfile.TemporaryDirectory(prefix="base-install-", dir=invocation_dir) as scratch:
            path = Path(scratch) / "inventory.json"
            write_private_receipt(path, canonical_json(inventory) + b"\n", "base inventory")
            runner = AnsibleRunner(launch.config, (owner,))
            runner.run_scoped_playbook(
                recipe.playbooks[0], path, ("vm_1",), launch.config["ssh_known_hosts_file"]
            )

    return install


def _run_phases(
    experiment, prepared, admission, launch, deployment, directory, run_id, transport,
    batch, flannel, attest_sshd, run_benchmark, benchmark_success_type, stack, progress,
):
    state_args = (experiment, prepared, deployment.owners, deployment.allocations)
    state = record_infrastructure(
        *state_args, str(run_id), deployment.bindings, datetime.now(timezone.utc)
    )
    lock_path = admission.base_path / ".continuum/experiment_lock.json"
    write_private_receipt(lock_path, prepared.serialized, "lock")
    write_state(*state_args, state)
    progress.phase = state.phase_completed

    declarations = prepared.plan.image_declarations
    vm_ids = tuple(sorted({vm_id for image in declarations for vm_id in image.target_vm_ids}))
    bound = {guest.vm_id: guest for guest in deployment.bindings}
    targets = {vm_id: bound[vm_id] for vm_id in vm_ids}
    registry = _enter_owned(
        stack, owned_registry(directory, run_id.hex, admission.registry_port),
        "registry", progress,
    )
    staged = stage_pinned_images(
        batch, registry, transport,
        max_declared_blob_bytes=admission.max_declared_blob_bytes,
    )
    proofs = attest_sshd(deployment, vm_ids)
    forwards = _enter_owned(
        stack,
        registry_forwards(
            registry, declarations, staged, targets,
            ssh_key=deployment.ssh_key, known_hosts=deployment.known_hosts,
            ssh_admissions=proofs,
        ),
        "forwards", progress,
    )
    runner = AnsibleRunner(launch.config, (launch.owner,))
    execute_software(
        experiment, prepared.plan, deployment.bindings, runner,
        ssh_key=deployment.ssh_key, known_hosts=deployment.known_hosts,
        invocation_dir=directory, staged_images=staged, forwards=forwards,
        flannel_source=flannel,
    )
    state = advance_state(state, *state_args, "software", datetime.now(timezone.utc))
    write_state(*state_args, state)
    progress.phase = state.phase_completed
    forwards.assert_live()
    result = run_benchmark(
        experiment, prepared.plan, deployment, runner, staged, forwards, directory
    )
    if type(result) is not benchmark_success_type:
        raise ValueError("benchmark did not return the admitted success result type")
    progress.benchmark = result
    state = advance_state(state, *state_args, "benchmark", datetime.now(timezone.utc))
    write_state(*state_args, state)
    progress.phase = state.phase_completed


def run_pilot(
    source, admission_path, *, repo_root, attest_sshd, run_benchmark, finalize_result,
    benchmark_success_type,
):
    """Run the staged pilot; caller binds the concrete benchmark and result adapters."""
    experiment = resolve_experiment(source)
    prepared = prepare_lock(experiment)
    admission = load_admission(admission_path)
    _validate_pilot(experiment, prepared, admission)
    scoped_ssh_options(admission.base_path / ".continuum/ssh/known_hosts")
    flannel = _read_flannel(admission.flannel_manifest)
    if not isinstance(benchmark_success_type, type) or benchmark_success_type.__module__ == "builtins":
        raise ValueError("pilot requires a concrete benchmark success result type")

    progress = _Progress()
    directory = None
    run_id = uuid4()
    with ExitStack() as stack:
        try:
            transport = _enter_owned(stack, RegctlTransport(admission.regctl), "regctl", progress)
            batch = preflight_pinned_images(
                prepared.plan.image_declarations, transport, mode=experiment.run.registry_refresh,
            )
            require_cold_blob_budget(
                batch, max_declared_blob_bytes=admission.max_declared_blob_bytes,
            )
            preflight_owned_registry(admission.registry_port)
            launch = qemu_runtime.prepare(
                experiment, repo_root=repo_root, base_recipes=_base_recipes(experiment, admission)
            )
            if launch.addresses != frozenset(admission.reserved_ips):
                raise ValueError("planned QEMU addresses differ from the admitted allocation")
            candidate = admission.evidence_root / run_id.hex
            candidate.mkdir(mode=0o700)
            try:
                validate_registry_invocation(candidate, run_id.hex, admission.registry_port)
            except (OSError, ValueError):
                candidate.rmdir()
                raise
            directory = candidate
            write_private_receipt(directory / "experiment_lock.json", prepared.serialized, "lock")
            _validate_host(admission)
            # RUN checks live host allocation again under its account guard before mutation.
            deployment = _enter_owned(
                stack,
                qemu_runtime.deploy(
                    launch, bridge=admission.bridge, gateway=admission.gateway,
                    reserved_ips=admission.reserved_ips, libvirt_uid=admission.libvirt_uid,
                    base_installer=_base_installer(launch, directory),
                ),
                "qemu", progress,
            )
            progress.deployment_entered = True
            _run_phases(
                experiment, prepared, admission, launch, deployment, directory, run_id,
                transport, batch, flannel, attest_sshd, run_benchmark, benchmark_success_type,
                stack, progress,
            )
        except BaseException as exc:
            progress.primary = exc

    if directory is None:
        if progress.primary is not None:
            raise progress.primary
        raise RuntimeError("pilot did not allocate an invocation directory")
    cleanup = "verified"
    if progress.cleanup_failures:
        cleanup = "failed"
    elif progress.uncertain_resources or not progress.deployment_entered:
        cleanup = "unverified"
    record = PilotCompletion(
        str(run_id), directory, "sha256:" + hashlib.sha256(prepared.serialized).hexdigest(),
        progress.phase, progress.benchmark, cleanup, progress.primary,
        tuple(progress.cleanup_failures), tuple(progress.uncertain_resources),
    )
    failure = progress.primary if progress.primary is not None else record.teardown_failure
    try:
        result = finalize_result(record)
    except Exception as exc:
        if failure is None:
            raise
        logging.error("Could not finalize failed pilot evidence")
        raise failure from exc
    if failure is not None:
        raise failure
    return result
