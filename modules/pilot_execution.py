"""Coordinate admitted fresh QEMU phases and historical retained preparation legs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
from ipaddress import IPv4Address
import json
import logging
import os
import pwd
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile
from uuid import UUID, uuid4

from infrastructure.ansible import AnsibleRunner, check_output, scoped_ssh_options
from infrastructure.machine import Machine
from infrastructure.orchestration_schema import guest_login_name, tier_from_base_name
from infrastructure.owned_registry import (
    owned_registry,
    preflight_owned_registry,
    validate_registry_invocation,
)
from infrastructure.pinned_image_registry import (
    RegctlTransport,
    SharedRegistry,
    preflight_pinned_images,
    preflight_shared_registry,
    require_cold_blob_budget,
    stage_pinned_images,
)
from infrastructure.qemu.qemu import BaseRecipe, validate_base_recipe_variables
from infrastructure.registry_forwarding import registry_forwards
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_experiment import Phase
from input.configuration.resolved_lock import prepare_lock, load_lock
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from input.configuration.validation_utils import is_int
from modules.infrastructure.qemu import runtime as qemu_runtime
from modules.infrastructure.qemu import host_workspace, python_bootstrap
from modules.infrastructure.qemu.directed_links import (
    verify_retained as verify_retained_links,
)
from modules.infrastructure.qemu.phase_attempt import begin_attempt, complete_attempt, _private_bytes
from modules.infrastructure.qemu.deployment_state import (
    advance_state,
    record_infrastructure,
    write_state,
)
from modules.software.kubernetes.runtime_assets import FLANNEL_MANIFEST_SHA256
from modules.software.phase_execution import (
    execute_software, retained_runtimes, verify_retained_software,
)
from modules.runtime_dispatch import (
    load_software_runtimes, software_action_groups, RetainedSoftwareEvidence,
)

_ADMISSION_LIMIT = 64 * 1024
_REGISTRY_PORT = 5000
_MAX_DECLARED_BLOB_BYTES = 8 * 1024**3
_PHASES = ("infrastructure", "software", "benchmark")
_BASE_PLAYBOOKS = {
    "kubernetes": "playbooks/resource_manager/k8s_base_install.yml",
    "endpoint_runtime": "playbooks/resource_manager/endpoint_base_install.yml",
}
_BASE_GROUPS = {tier: "base_" + tier for tier in ("cloud", "edge", "endpoint")}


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
    regctl: Path | None
    flannel_manifest: Path | None
    guest_python_bundle: Path
    guest_python_manifest: Path
    physical_hosts: tuple[qemu_runtime.OwnerAdmission, ...] = ()
    local_host: qemu_runtime.OwnerAdmission | None = None
    python_launcher: Path | None = None
    python_sha256: str | None = None
    registry_namespace: str | None = None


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
    delete_requested: bool = True
    deployment_teardown: str | None = None
    retained_artifacts: tuple[tuple[str, str], ...] = ()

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
    if admission.python_launcher is not None:
        if Path(sys.executable).absolute() != admission.python_launcher:
            raise ValueError('Continuum venv invocation path changed')
        with admission.python.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != admission.python_sha256:
            raise ValueError('Continuum launcher executable bytes changed')


def _trusted_ancestors(path: Path) -> None:
    for ancestor in (path, *path.parents):
        info = ancestor.stat()
        if info.st_uid not in {0, os.geteuid()} or (
            info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        ):
            raise ValueError(f"pilot path has an untrusted ancestor: {ancestor}")


def _physical_hosts(payload):
    if payload['schema_version'] == 1:
        if 'physical_hosts' in payload:
            raise ValueError('physical_hosts requires admission schema version 2')
        return ()
    rows = payload.get('physical_hosts')
    if not isinstance(rows, list) or not rows:
        raise ValueError('admission v2 requires explicit physical_hosts')
    hosts = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            'owner_id', 'uid', 'machine_id', 'real_root', 'libvirt_uid',
        }:
            raise ValueError('unexpected physical host admission fields')
        root = row['real_root']
        if (not isinstance(root, str) or '\0' in root or not Path(root).is_absolute()
            or str(Path(root)) != root or '..' in Path(root).parts):
            raise ValueError('physical host real_root requires an absolute lexical path')
        # This is a foreign path. Only the actual owning host may resolve it.
        hosts.append(qemu_runtime.OwnerAdmission(**{**row, 'real_root': Path(root)}))
    qemu_runtime.validate_owner_admissions(tuple(hosts), tuple(row.owner_id for row in hosts))
    return tuple(hosts)


def _owner_options(admission):
    options = {'owner_admissions': admission.physical_hosts} if admission.physical_hosts else {}
    if admission.local_host is not None:
        options['local_admission'] = admission.local_host
    return options


def output_root(experiment, output_dir=None):
    """Validate an existing private output or its trusted parent without creating it."""
    base = Path(experiment.provider.config['base_path'])
    path = Path(output_dir) if output_dir is not None else base.with_name(base.name+'-results')
    return _validate_output(base, path)


def _validate_output(base, path):
    """Check the ordinary output destination before and after invocation preparation."""
    path = path.expanduser().absolute()
    if (path == base or path in base.parents or base in path.parents
        or path.parent.resolve(strict=True) != path.parent or path.is_symlink()):
        raise ValueError('Continuum requires separate canonical workspace and private output')
    _trusted_ancestors(path.parent)
    if path.exists():
        info = path.stat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError('Continuum output must be an owner-private directory')
    return path


def consumed_tools(experiment, prepared=None):
    """Verify exactly the locally supplied inputs consumed by selected phases."""
    prepared = prepared or prepare_lock(experiment)
    tools = experiment.provider.config.get('tools', {})
    names = {'guest_python_bundle', 'guest_python_manifest'}
    declarations = prepared.plan.image_declarations
    if declarations:
        names.add('regctl')
    if any(module.descriptor.name in {'kubernetes', 'kubeedge', 'kubecontrol', 'kube_kata'}
           for module in experiment.software):
        names.add('flannel_manifest')
    paths = {}
    for name in sorted(names):
        if name not in tools:
            raise ValueError(f'provider.config.tools.{name} is required by selected phases')
        paths[name] = _canonical_path(tools[name], name)
        if not paths[name].is_file():
            raise ValueError(f'provider.config.tools.{name} must name a regular file')
    python_bootstrap.prepare_bundle(paths['guest_python_bundle'], paths['guest_python_manifest'])
    if 'regctl' in paths:
        with RegctlTransport(paths['regctl']):
            pass
    if 'flannel_manifest' in paths:
        _read_flannel(paths['flannel_manifest'])
    return paths


def prepare_invocation(experiment, *, output_dir=None, repo_root, prepared=None):
    """Prepare ordinary three-document inputs and observed host facts without provisioning."""
    prepared = prepared or prepare_lock(experiment)
    if prepared.experiment is not experiment:
        raise ValueError('Invocation preparation requires the same resolved experiment')
    options = experiment.provider.config
    base = validate_workspace(experiment, fresh=experiment.run.required_prior_phase is None)
    account = pwd.getpwuid(os.geteuid())
    evidence = output_root(experiment, output_dir)
    paths = consumed_tools(experiment, prepared)
    recipes = _base_recipes(experiment, prepared, None, repo_root=repo_root)
    rows = qemu_runtime.observe_owners(experiment)
    expected = ('local', *options['external_physical_machines'])
    if tuple(row.owner_id for row in rows) != expected:
        raise ValueError('Observed physical owners differ from configured transports')
    local, *remote = rows
    executable = Path(sys.executable).resolve(strict=True)
    with executable.open('rb') as stream:
        executable_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
    admission = PilotAdmission(
        local.uid, local.machine_id, executable, base, evidence,
        options.get('bridge', 'virbr0'), options.get('gateway', options['ip']['prefix']+'.'+
                                                    str(options['ip']['middle'])+'.1'),
        (), local.libvirt_uid, options.get('registry_port', _REGISTRY_PORT),
        _MAX_DECLARED_BLOB_BYTES,
        paths.get('regctl'), paths.get('flannel_manifest'), paths['guest_python_bundle'],
        paths['guest_python_manifest'], tuple(remote), local,
        Path(sys.executable).absolute(), executable_sha,
        registry_namespace=options.get('registry_namespace'),
    )
    _validate_host(admission)
    capacities = _admitted_capacities(experiment, admission)
    if experiment.run.required_prior_phase is not None:
        # Retained admission uses this same deterministic allocation helper. Fresh
        # recipe planning deliberately rejects resume requests and cannot be reused.
        launch = qemu_runtime._plan_guests(  # pylint: disable=protected-access
            experiment, capacities, repo_root, account.pw_name)
    else:
        launch = qemu_runtime.plan(experiment, capacities, repo_root=repo_root,
                                   username=account.pw_name, base_recipes=recipes,
                                   owner_admissions=tuple(remote))
        qemu_runtime.inspect_workspace_cache(launch, local.libvirt_uid)
    addresses = (launch.workload_addresses if experiment.run.required_prior_phase is not None
                 else launch.addresses)
    return replace(admission, reserved_ips=tuple(sorted(addresses)))


def validate_workspace(experiment, *, fresh=False):
    """Check the configured local workspace before any selected runner child starts."""
    base = _canonical_path(experiment.provider.config['base_path'], 'base_path')
    if (not base.is_dir() or base == Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve()
        or base.stat().st_uid != os.geteuid() or base.stat().st_mode & 0o022):
        raise ValueError('Continuum requires a dedicated owned workspace')
    _trusted_ancestors(base)
    if fresh:
        host_workspace.fresh_layout(base)
    return base


def _invocation(admission, *, retained=False):
    """Recheck prepared invocation inputs immediately before a phase route starts."""
    if not isinstance(admission, PilotAdmission):
        raise ValueError('Canonical execution requires prepared invocation inputs')
    _validate_host(admission)
    base = admission.base_path
    if not retained:
        host_workspace.fresh_layout(base)
    if not admission.evidence_root.exists():
        admission.evidence_root.mkdir(mode=0o700)
    # Reuse the same output trust policy before writing invocation evidence.
    _validate_output(base, admission.evidence_root)
    return admission


def _record_invocation(directory, admission):
    """Retain observed preparation facts alongside the existing lock and phase evidence."""
    owners = tuple(row for row in (admission.local_host, *admission.physical_hosts)
                   if row is not None)
    document = {
        'kind': 'ContinuumInvocation', 'schema_version': 1,
        'workspace': str(admission.base_path), 'output_root': str(admission.evidence_root),
        'python': {'invoked': str(admission.python_launcher or admission.python),
                   'executable': str(admission.python), 'sha256': admission.python_sha256},
        'owners': [{**asdict(row), 'real_root': str(row.real_root)} for row in owners],
        'reserved_ips': list(admission.reserved_ips), 'bridge': admission.bridge,
        'gateway': admission.gateway, 'registry_port': admission.registry_port,
        'max_declared_blob_bytes': admission.max_declared_blob_bytes,
    }
    if admission.registry_namespace is not None:
        document['registry_namespace'] = admission.registry_namespace
    write_private_receipt(directory/'invocation.json', canonical_json(document)+b'\n',
                          'invocation preparation')


def _admitted_capacities(experiment, admission):
    expected = experiment.provider.config['external_physical_machines']
    qemu_runtime.validate_owner_admissions(admission.physical_hosts, expected)
    return qemu_runtime.admit_hosts({}, (
        Machine('local', True), *(Machine(name, False) for name in expected)))


def load_admission(path: Path, *, retained=False) -> PilotAdmission:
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
    path_keys = (
        "python", "base_path", "evidence_root", "regctl",
        "guest_python_bundle", "guest_python_manifest",
    )
    number_keys = ("uid", "libvirt_uid", "registry_port", "max_declared_blob_bytes")
    required = set(path_keys + number_keys + ("machine_id", "bridge", "gateway", "reserved_ips"))
    if (
        not isinstance(payload, dict)
        or not required | {"kind", "schema_version"} <= set(payload)
        or not set(payload) <= required | {"kind", "schema_version", "flannel_manifest",
                                           "physical_hosts"}
        or payload["kind"] != "ContinuumPilotAdmission"
        or not is_int(payload["schema_version"]) or payload["schema_version"] not in (1, 2)
    ):
        raise ValueError("unexpected pilot admission schema or fields")
    physical_hosts = _physical_hosts(payload)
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
    flannel = payload.get("flannel_manifest")
    paths["flannel_manifest"] = (
        None if flannel is None else _canonical_path(flannel, "flannel_manifest")
    )
    admission = PilotAdmission(
        **paths, **{key: payload[key] for key in number_keys},
        machine_id=payload["machine_id"], bridge=payload["bridge"], gateway=gateway,
        reserved_ips=addresses, physical_hosts=physical_hosts,
    )
    _validate_host(admission)
    base, evidence = admission.base_path, admission.evidence_root
    if (
        not base.is_dir() or base.stat().st_uid != admission.uid
        or base.stat().st_mode & 0o022
        or not evidence.is_dir() or evidence.stat().st_uid != admission.uid
        or stat.S_IMODE(evidence.stat().st_mode) != 0o700
        or evidence == base or evidence in base.parents or base in evidence.parents
    ):
        raise ValueError(
            "pilot requires an admitted owned QEMU directory and separate private evidence"
        )
    _trusted_ancestors(base)
    _trusted_ancestors(evidence)
    if not retained:
        host_workspace.fresh_layout(base)
    if any(not paths[key].is_file() for key in (
        "python", "regctl", "guest_python_bundle", "guest_python_manifest",
    )):
        raise ValueError("pilot launcher and artifact admissions must name regular files")
    if flannel is not None and not paths["flannel_manifest"].is_file():
        raise ValueError("pilot Flannel admission must name a regular file")
    return admission


def _read_flannel(path: Path) -> bytes:
    with path.open("rb") as stream:
        contents = stream.read(1024 * 1024)
    if hashlib.sha256(contents).hexdigest() != FLANNEL_MANIFEST_SHA256:
        raise ValueError("pilot Flannel manifest differs from the exact release hash")
    return contents


def _software_flannel(experiment, admission):
    """Collect the existing Kubernetes asset only for its selected software owner."""
    if not any(module.descriptor.name in {"kubernetes", "kubeedge", "kubecontrol", "kube_kata"}
               for module in experiment.software):
        return None
    if admission.flannel_manifest is None:
        raise ValueError("selected Kubernetes requires an admitted flannel_manifest")
    return _read_flannel(admission.flannel_manifest)


def _validate_pilot(experiment, prepared, admission):
    options = experiment.provider.config
    qemu_runtime.validate_owner_admissions(admission.physical_hosts,
                                          options['external_physical_machines'])
    if (
        experiment.run.targets not in (("infrastructure",), ("infrastructure", "software"), _PHASES)
        or experiment.run.prepare_for_resume
        or experiment.run.required_prior_phase is not None
        or experiment.provider.descriptor.name != "qemu"
        or ("benchmark" in experiment.run.targets and not options["delete_on_exit"])
        or Path(options["base_path"]) != admission.base_path
    ):
        raise ValueError("pilot requires admitted fresh QEMU with teardown")
    if experiment.run.targets == ("infrastructure",) and experiment.software:
        raise ValueError("fresh infrastructure-only with selected software requires retained preparation")
    if prepared.experiment is not experiment or prepared.plan.targets != experiment.run.targets:
        raise ValueError("pilot requires the exact prepared experiment and target phases")


def _validate_stock_topology(experiment):
    resources = experiment.infrastructure.resources
    controllers = {
        vm.vm_id for vm in resources if vm.tier == "cloud" and vm.tags.get("role") == "controller"
    }
    workers = {
        vm.vm_id for vm in resources if vm.tier == "cloud" and vm.tags.get("role") == "worker"
    }
    endpoints = {vm.vm_id for vm in resources if vm.tier == "endpoint"}
    if (len(controllers) != 1 or len(workers) != 1 or len(endpoints) not in (1, 2)
        or len(resources) != 2 + len(endpoints)):
        raise ValueError("pilot requires one controller, one worker and one or two endpoints")
    assignments = {
        module.descriptor.name: set(module.assigned_vm_ids) for module in experiment.software
    }
    if assignments != {"kubernetes": controllers | workers, "endpoint_runtime": endpoints}:
        raise ValueError("pilot software must own the exact cloud and endpoint assignments")

    return controllers, workers, endpoints


def _base_recipes(experiment, prepared, admission, *, repo_root):
    """Admit full software intent and collect module-owned recipes before host effects."""
    if prepared.experiment is not experiment:
        raise ValueError("base recipes require the exact prepared experiment")
    port = experiment.provider.config.get('registry_port', _REGISTRY_PORT)
    if admission is not None and admission.registry_port != port:
        raise ValueError('Admitted registry port differs from resolved configuration')
    runtimes = load_software_runtimes(experiment, prepared.plan, repo_root=repo_root)
    authority = f"127.0.0.1:{port}"
    selections = {module.id: module for module in experiment.software}
    recipes = {
        owner.id: runtime.base_recipe(selections[owner.id], authority)
        for owner, runtime in runtimes.items()
    }
    if any(not isinstance(recipe, BaseRecipe) for recipe in recipes.values()):
        raise ValueError("software module must return a typed QEMU base recipe")
    for recipe in recipes.values():
        validate_base_recipe_variables(recipe.variables)
    identity = python_bootstrap.cache_identity(
        experiment.provider.config.get("guest_release", "20.04"))
    if any(
        set(recipe.variables).intersection(identity)
        or any(key.startswith(("ansible_", "continuum_guest_python_"))
               for key in recipe.variables)
        for recipe in recipes.values()
    ):
        raise ValueError("software module supplied reserved guest Python recipe identity")
    return {
        owner: BaseRecipe(recipe.playbooks, {**recipe.variables, **identity})
        for owner, recipe in recipes.items()
    }


def _shared_registry(admission, prepared):
    options = prepared.experiment.provider.config
    namespace = options.get('registry_namespace')
    if (admission.registry_namespace != namespace
        or admission.registry_port != options.get('registry_port', _REGISTRY_PORT)):
        raise ValueError('Admitted registry differs from resolved configuration')
    if namespace is None:
        return None
    software = tuple(image for phase in prepared.plan.phases if phase.phase == 'software'
                     for image in phase.images)
    return SharedRegistry(f'127.0.0.1:{admission.registry_port}', namespace, software)


def _preflight_registry(admission, prepared):
    shared = _shared_registry(admission, prepared)
    if shared is None:
        preflight_owned_registry(admission.registry_port)
    else:
        preflight_shared_registry(shared)


def _enter_registry(stack, admission, prepared, directory, run_id, progress):
    shared = _shared_registry(admission, prepared)
    if shared is not None:
        preflight_shared_registry(shared)
        return shared
    return _enter_owned(stack, owned_registry(directory, run_id.hex, admission.registry_port),
                        'registry', progress)


def _python_installation(bundle, target, directory, progress, *, ssh_key, known_hosts,
                         binding=None, verify_only=False):
    """Retain each successful typed observation and preserve exact failure uncertainty."""
    try:
        options = {"ssh_key": ssh_key, "known_hosts": known_hosts}
        if verify_only:
            proof = python_bootstrap.verify_guest(bundle, target, **options)
        else:
            proof = python_bootstrap.bootstrap_guest(
                bundle, target, invocation_dir=directory, **options,
            )
        python_bootstrap.validate_installation(proof, target)
        receipt = {"kind": "ContinuumGuestPythonObservation", "schema_version": 1,
                   "verification_only": verify_only, "installation": asdict(proof)}
        if binding is None:
            filename = f"python-base-{target.name}.json"
        else:
            filename = f"python-vm-{binding.vm_id}.json"
            receipt["guest_binding"] = {
                **asdict(binding), "overlay_path": str(binding.overlay_path),
                "cloud_init_path": str(binding.cloud_init_path),
            }
        write_private_receipt(directory / filename, canonical_json(receipt) + b"\n",
                              "guest Python observation")
        return proof
    except BaseException:
        progress.uncertain_resources.append(f"guest-python:{target.name}@{target.ip}")
        raise


def _workload_python(bundle, deployment, directory, progress, *, verify_only=False):
    """Drain bounded independent guest work before the surrounding phase can advance."""
    def install(binding, guest_progress):
        return _python_installation(
            bundle, python_bootstrap.PythonTarget(
                binding.name, binding.ip, guest_login_name(binding.name),
                deployment.guest_release,
            ), directory, guest_progress, ssh_key=deployment.ssh_key,
            known_hosts=deployment.known_hosts, binding=binding, verify_only=verify_only,
        )
    if len(deployment.bindings) < 2:
        return {binding.vm_id: install(binding, progress) for binding in deployment.bindings}
    selected = [(binding, _Progress()) for binding in deployment.bindings]
    results, failures = {}, []
    with ThreadPoolExecutor(max_workers=min(4, len(selected))) as executor:
        futures = [executor.submit(install, binding, guest_progress)
                   for binding, guest_progress in selected]
        for (binding, guest_progress), future in zip(selected, futures):
            try:
                results[binding.vm_id] = future.result()
            except BaseException as error:
                failures.append((binding.vm_id, error))
    for _binding, guest_progress in selected:
        progress.uncertain_resources.extend(guest_progress.uncertain_resources)
    if failures:
        _vm_id, primary = failures[0]
        for vm_id, error in failures[1:]:
            primary.add_note(f'Additional guest Python failure for VM {vm_id}: {error}')
        raise primary
    return results


def _software_python(experiment, prepared, installations):
    groups = software_action_groups(experiment, prepared.plan)
    selected = {vm_id for actions in groups.values() for entry in actions
                for vm_id in entry.action.vm_ids}
    return {vm_id: installations[vm_id] for vm_id in selected}


def _base_installer(launch, invocation_dir, bundle, progress):
    """Bind the callback to the launch's exact authenticated base slots and recipes."""
    def install(owner, name, ip, recipe):
        if (
            owner not in launch.owners or name not in owner.base_names
            or owner.base_ips[owner.base_names.index(name)] != ip
            or launch.config["qemu_base_recipes"].get(name) is not recipe
            or any(key.startswith("ansible_") for key in recipe.variables)
        ):
            raise ValueError("base installer received an unadmitted base slot or variables")
        tier = tier_from_base_name(name)
        group = _BASE_GROUPS.get(tier)
        generic = (
            tier is None and name == f"base{launch.owners.index(owner)}_{launch.config['username']}"
            and owner.base_names == [name]
            and launch.config.get('canonical_orchestrator') is None
            and launch.config['domains']['run']['targets'] == ['infrastructure']
            and launch.config['domains']['software']['modules'] == [
                {'id': 'none', 'type': 'none', 'config': {}},
            ]
            and recipe.playbooks == ('playbooks/infrastructure/common_base_install.yml',)
            and all(type(recipe.variables.get(key)) is type(value)
                    and recipe.variables[key] == value
                    for key, value in python_bootstrap.cache_identity(
                        launch.config.get("infrastructure", {}).get("guest_release", "20.04")).items())
        )
        if ((group is None and not generic) or not recipe.playbooks
            or recipe.playbooks[-1] != "playbooks/infrastructure/common_base_install.yml"):
            raise ValueError("base installer requires its admitted tier and common recipe")
        target = python_bootstrap.PythonTarget(
            name, ip, guest_login_name(name),
            launch.config.get("infrastructure", {}).get("guest_release", "20.04"),
        )
        # QEMU checks this exact held base slot immediately before this callback.
        proof = _python_installation(
            bundle, target, invocation_dir, progress,
            ssh_key=Path(launch.config["ssh_key"]),
            known_hosts=Path(launch.config["ssh_known_hosts_file"]),
        )
        alias = "vm_1"
        hosts = {alias: {
                "ansible_host": ip, "ansible_user": guest_login_name(name),
                "ansible_ssh_private_key_file": launch.config["ssh_key"],
                "ansible_python_interpreter": proof.ansible_interpreter,
        }}
        base = {"hosts": hosts} if generic else {"children": {group: {"hosts": hosts}}}
        inventory = {"all": {
            "vars": {**recipe.variables, "continuum_enable_mahimahi":
                     recipe.variables.get('continuum_enable_mahimahi', False)},
            "children": {"base": base},
        }}
        with tempfile.TemporaryDirectory(prefix="base-install-", dir=invocation_dir) as scratch:
            path = Path(scratch) / "inventory.json"
            write_private_receipt(path, canonical_json(inventory) + b"\n", "base inventory")
            runner = AnsibleRunner(launch.config, launch.owners)
            for ordinal, playbook in enumerate(recipe.playbooks):
                result = runner.run_scoped_playbook(
                    playbook, path, (alias,), launch.config["ssh_known_hosts_file"],
                    check=False, allow_rescued=True,
                )
                owner_index = launch.owners.index(owner)
                receipt = {
                    "kind": "ContinuumBasePlayOutput", "schema_version": 1,
                    "owner": owner.name, "owner_index": owner_index, "base": name,
                    "playbook": playbook, "playbook_ordinal": ordinal,
                    "stdout": result[0], "stderr": result[1],
                }
                filename = f"base-play-{owner_index}-{name}-{ordinal}.json"
                try:
                    write_private_receipt(invocation_dir / filename,
                                          canonical_json(receipt) + b"\n", "base play output")
                except BaseException as retention_error:
                    try:
                        check_output(result, expected_hosts=(alias,))
                    except BaseException as primary:
                        primary.add_note(
                            f"Base play output retention also failed: {retention_error}")
                        raise
                    raise
                check_output(result, expected_hosts=(alias,))

    return install


def _snapshot_fresh_network(experiment, admission, deployment, directory):
    """Preserve the provider's exact owned link evidence before runtime teardown."""
    required = experiment.provider.config["netperf"] or experiment.infrastructure.network.emulation
    source = deployment.network_validation_path
    if source is None:
        if required:
            raise ValueError("fresh network validation evidence is required")
        return
    expected = admission.base_path / ".continuum/network_validation.json"
    if not required or Path(source) != expected:
        raise ValueError("fresh network evidence differs from the admitted runtime path")
    raw = _private_bytes(expected)
    payload = json.loads(raw)
    if (not isinstance(payload, dict) or payload.get("schema_version") != 1
        or payload.get("status") != "complete"):
        raise ValueError("fresh network validation did not complete")
    write_private_receipt(directory / "network_validation.json", raw, "network validation snapshot")


def _fresh_network_artifacts(experiment):
    required = experiment.provider.config["netperf"] or experiment.infrastructure.network.emulation
    artifacts = (
        (("infrastructure.network_validation", "network_validation.json"),) if required else ())
    if experiment.infrastructure.network.trace_pair is not None:
        artifacts += (("infrastructure.replay_validation", "replay_validation.json"),)
    return artifacts


def _snapshot_final_replay(experiment, admission, directory, progress):
    """Capture final guest cleanup after the deployment context closes, including failures."""
    if directory is None or experiment.infrastructure.network.trace_pair is None:
        return
    source = admission.base_path/'.continuum/replay_validation.json'
    try:
        if not source.exists() and progress.primary is not None:
            return  # Admission/base setup failed before any replay scope existed.
        raw = _private_bytes(source)
        write_private_receipt(directory/'replay_validation.json', raw, 'final replay snapshot')
        payload = json.loads(raw)
        if (not isinstance(payload, dict) or not is_int(payload.get('schema_version'))
            or payload.get('schema_version') != 1):
            raise ValueError('invalid final replay evidence')
        if (payload.get('status') != 'complete' or payload.get('cleanup') != 'verified'):
            if progress.primary is None and not progress.cleanup_failures:
                raise ValueError('replay execution or live cleanup did not complete')
    except Exception as error:  # Preserve the original phase failure and evidence uncertainty.
        progress.cleanup_failures.append(('qemu-replay-evidence', error))
        progress.uncertain_resources.append('qemu-replay-evidence')


def _check_deployment(deployment):
    if deployment.guard_check is not None:
        deployment.guard_check()


def _snapshot_guest_trust(deployment, directory):
    """Retain public guest pins before normal teardown retires the live trust file."""
    _check_deployment(deployment)
    write_private_receipt(directory / 'guest_known_hosts', _private_bytes(deployment.known_hosts),
                          'public guest SSH trust snapshot')


def _trust_artifacts(directory, *, required=False):
    trust = (('infrastructure.guest_known_hosts', 'guest_known_hosts'),) if (
        required or (directory / 'guest_known_hosts').exists()) else ()
    invocation = (('infrastructure.invocation', 'invocation.json'),) if (
        directory/'invocation.json').exists() else ()
    return (*trust, *invocation)


def _run_phases(
    experiment, prepared, admission, launch, deployment, directory, run_id, transport,
    batch, flannel, attest_sshd, run_benchmark, benchmark_success_type, stack, progress,
    python_installations, *, snapshot=False,
):
    _check_deployment(deployment)
    _snapshot_guest_trust(deployment, directory)
    _snapshot_fresh_network(experiment, admission, deployment, directory)
    state_args = (experiment, prepared, deployment.owners, deployment.allocations)
    state = record_infrastructure(
        *state_args, str(run_id), deployment.bindings, datetime.now(timezone.utc)
    )
    lock_path = admission.base_path / ".continuum/experiment_lock.json"
    write_private_receipt(lock_path, prepared.serialized, "lock")
    _save_phase_state(state_args, state, directory, progress, snapshot=snapshot)
    if "software" not in prepared.plan.targets:
        return

    declarations = tuple(image for phase in prepared.plan.phases
                         if phase.phase in prepared.plan.targets for image in phase.images)
    vm_ids = tuple(sorted({vm_id for image in declarations for vm_id in image.target_vm_ids}))
    bound = {guest.vm_id: guest for guest in deployment.bindings}
    targets = {vm_id: bound[vm_id] for vm_id in vm_ids}
    staged, forwards = (), None
    if declarations:
        registry = _enter_registry(stack, admission, prepared, directory, run_id, progress)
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
    runner = AnsibleRunner(launch.config, launch.owners)
    _check_deployment(deployment)
    execute_software(
        experiment, prepared.plan, deployment.bindings, runner,
        ssh_key=deployment.ssh_key, known_hosts=deployment.known_hosts,
        invocation_dir=directory, staged_images=staged, forwards=forwards,
        flannel_source=flannel,
        python_installations=_software_python(experiment, prepared, python_installations),
    )
    _check_deployment(deployment)
    state = advance_state(state, *state_args, "software", datetime.now(timezone.utc))
    _save_phase_state(state_args, state, directory, progress, snapshot=snapshot)
    if forwards is not None:
        forwards.assert_live()
    if "benchmark" not in prepared.plan.targets:
        return
    _check_deployment(deployment)
    result = run_benchmark(
        experiment, prepared.plan, deployment, runner, staged, forwards, directory
    )
    if type(result) is not benchmark_success_type:
        raise ValueError("benchmark did not return the admitted success result type")
    _check_deployment(deployment)
    progress.benchmark = result
    state = advance_state(state, *state_args, "benchmark", datetime.now(timezone.utc))
    _save_phase_state(state_args, state, directory, progress, snapshot=snapshot)


def _save_phase_state(state_args, state, directory, progress, *, snapshot):
    path = write_state(*state_args, state)
    progress.phase = state.phase_completed
    if snapshot:
        write_private_receipt(directory / "deployment_state.json", path.read_bytes(), "state snapshot")


def run_pilot(
    source, admission_path=None, *, repo_root, attest_sshd, output_dir=None,
    run_benchmark=None, finalize_result=None,
    benchmark_success_type=None, run_id=None, expected_lock_sha256=None,
    expected_state_sha256=None,
):
    """Run admitted fresh target phases or one supported retained preparation leg."""
    callbacks = (run_benchmark, finalize_result, benchmark_success_type)
    if any(callback is None for callback in callbacks) and not all(
        callback is None for callback in callbacks
    ):
        raise ValueError("pilot benchmark callbacks must be all supplied or all omitted")
    experiment = resolve_experiment(source)
    prepared = prepare_lock(experiment)
    if experiment.run.targets not in (('infrastructure',), ('software',), ('benchmark',),
                                       ('infrastructure', 'software'), _PHASES):
        raise ValueError('pilot does not support the requested retained benchmark phase route')
    from modules.runtime_dispatch import load_benchmark_runtime

    runtime = (load_benchmark_runtime(prepared, repo_root=repo_root)
               if experiment.benchmark is not None and 'benchmark' in experiment.run.targets
               else None)
    if expected_state_sha256 is not None:
        if (run_id is None or experiment.run.required_prior_phase is None
            or not isinstance(expected_state_sha256, str)
            or not re.fullmatch('sha256:[0-9a-f]{64}', expected_state_sha256)):
            raise ValueError('expected predecessor state requires a retained runner handoff')
    handoff = {}
    if run_id is not None or expected_lock_sha256 is not None:
        if (not isinstance(run_id, str) or not re.fullmatch('[0-9a-f]{32}', run_id)
            or UUID(hex=run_id).version != 4
            or not isinstance(expected_lock_sha256, str)
            or not re.fullmatch('sha256:[0-9a-f]{64}', expected_lock_sha256)):
            raise ValueError('runner handoff requires a paired UUID4 and exact lock SHA-256')
        actual = 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest()
        if actual != expected_lock_sha256:
            raise ValueError('runner expected lock differs from the actual prepared lock')
        run_id = UUID(hex=run_id)
        admission = admission_path or prepare_invocation(
            experiment, output_dir=output_dir, repo_root=repo_root, prepared=prepared)
        if os.path.lexists(admission.evidence_root/run_id.hex):
            raise ValueError('runner invocation evidence already exists')
        handoff['run_id'] = run_id
        admission_path = admission
    if expected_state_sha256 is not None:
        handoff['expected_state_sha256'] = expected_state_sha256
    if admission_path is None:
        admission_path = prepare_invocation(experiment, output_dir=output_dir,
                                             repo_root=repo_root, prepared=prepared)
    if experiment.run.targets == ("benchmark",):
        return _run_retained_benchmark(
            experiment, prepared, admission_path, repo_root=repo_root, attest_sshd=attest_sshd,
            run_benchmark=run_benchmark, finalize_result=finalize_result,
            benchmark_success_type=benchmark_success_type,
            benchmark_runtime=runtime,
            **handoff,
        )
    if (experiment.run.targets == ("software",)
        or (experiment.run.targets == ("infrastructure",) and experiment.run.prepare_for_resume)):
        return _run_retained_experiment(
            experiment, prepared, admission_path, repo_root=repo_root, attest_sshd=attest_sshd,
            **handoff,
        )
    if experiment.run.targets in (("infrastructure",), ("infrastructure", "software")):
        return _run_fresh_phase_experiment(
            experiment, prepared, admission_path, repo_root=repo_root, attest_sshd=attest_sshd,
            **handoff,
        )
    if experiment.run.targets != _PHASES:
        raise ValueError("pilot does not support the requested retained benchmark phase route")
    if run_benchmark is None:
        from modules.benchmarks.execution import BenchmarkExecution

        run_benchmark = runtime.run_benchmark
        finalize_result = runtime.finalize_result
        benchmark_success_type = BenchmarkExecution
    admission = _invocation(admission_path)
    _validate_pilot(experiment, prepared, admission)
    bundle = python_bootstrap.prepare_bundle(
        admission.guest_python_bundle, admission.guest_python_manifest,
    )
    scoped_ssh_options(admission.base_path / ".continuum/ssh/known_hosts")
    flannel = _software_flannel(experiment, admission)
    if not isinstance(benchmark_success_type, type) or benchmark_success_type.__module__ == "builtins":
        raise ValueError("pilot requires a concrete benchmark success result type")
    recipes = _base_recipes(experiment, prepared, admission, repo_root=repo_root)
    qemu_runtime.validate_request(experiment, base_recipes=recipes, repo_root=repo_root)

    progress = _Progress()
    directory = None
    run_id = run_id or uuid4()
    with ExitStack() as stack:
        try:
            transport = _enter_owned(stack, RegctlTransport(admission.regctl), "regctl", progress)
            batch = preflight_pinned_images(
                prepared.plan.image_declarations, transport, mode=experiment.run.registry_refresh,
            )
            require_cold_blob_budget(
                batch, max_declared_blob_bytes=admission.max_declared_blob_bytes,
            )
            _preflight_registry(admission, prepared)
            launch = qemu_runtime.prepare(
                experiment, repo_root=repo_root, base_recipes=recipes, **_owner_options(admission),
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
            _record_invocation(directory, admission)
            _validate_host(admission)
            # RUN checks live host allocation again under its account guard before mutation.
            deployment = _enter_owned(
                stack,
                qemu_runtime.deploy(
                    launch, bridge=admission.bridge, gateway=admission.gateway,
                    reserved_ips=admission.reserved_ips, libvirt_uid=admission.libvirt_uid,
                    base_installer=_base_installer(launch, directory, bundle, progress),
                ),
                "qemu", progress,
            )
            progress.deployment_entered = True
            python_installations = _workload_python(bundle, deployment, directory, progress)
            _run_phases(
                experiment, prepared, admission, launch, deployment, directory, run_id,
                transport, batch, flannel, attest_sshd, run_benchmark, benchmark_success_type,
                stack, progress, python_installations,
            )
        except BaseException as exc:
            progress.primary = exc

    _snapshot_final_replay(experiment, admission, directory, progress)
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
        retained_artifacts=(*_fresh_network_artifacts(experiment),
                            *_trust_artifacts(directory, required=progress.phase is not None)),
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


@dataclass(frozen=True)
class PhaseLegCompletion:
    """Phase-only evidence, including the unchanged historical retained-leg representation."""

    run_id: str
    directory: Path
    lock_sha256: str
    phase_completed: Phase | None
    guests: str
    cleanup: str
    primary_failure: BaseException | None
    cleanup_failures: tuple[tuple[str, BaseException], ...]
    uncertain_resources: tuple[str, ...]
    same_source_revision: str = "operator-precondition"
    targets: tuple[Phase, ...] = ()
    delete_requested: bool | None = None
    deployment_teardown: str | None = None


class PhaseLegFailure(RuntimeError):
    """Preserve primary and independent cleanup evidence for a failed phase leg."""

    def __init__(self, completion):
        self.completion = completion
        primary = completion.primary_failure
        super().__init__(str(primary) if primary is not None else "retained leg cleanup failed")


RetainedLegCompletion = PhaseLegCompletion
RetainedLegFailure = PhaseLegFailure


def _leg_receipt(result):
    """Shared nonbenchmark receipt fields; the original retained variant stays readable."""
    return {
        "schema_version": 1, "run_id": result.run_id, "lock_sha256": result.lock_sha256,
        "phase_completed": result.phase_completed, "guests": result.guests,
        "temporary_resource_cleanup": result.cleanup,
        "primary_failure_type": (
            type(result.primary_failure).__name__ if result.primary_failure is not None else None
        ),
        "cleanup_failures": [
            {"resource": name, "failure_type": type(error).__name__}
            for name, error in result.cleanup_failures
        ],
        "uncertain_resources": result.uncertain_resources,
    }


def read_fresh_phase_result(directory, prepared, *, run_id):
    """Read the exact saved fresh-phase receipt, lock and bound state without effects."""
    directory = Path(directory)
    if directory.resolve(strict=True) != directory:
        raise ValueError('fresh phase result requires a canonical directory')
    _receipt_raw, receipt = _retained_document(directory/'phase_leg.json')
    lock_raw, _lock = _retained_document(directory/'experiment_lock.json')
    state_raw, state = _retained_document(directory/'deployment_state.json')
    if lock_raw != prepared.serialized:
        raise ValueError('fresh phase result differs from the expected lock')
    targets = prepared.experiment.run.targets
    delete = prepared.experiment.provider.config['delete_on_exit']
    teardown = 'succeeded' if delete else 'not_requested'
    expected = {
        'kind': 'ContinuumPhaseLeg', 'schema_version': 1, 'run_id': str(UUID(str(run_id))),
        'lock_sha256': 'sha256:'+hashlib.sha256(lock_raw).hexdigest(),
        'requested_targets': list(targets), 'phase_completed': targets[-1],
        'guests': 'deleted' if delete else 'intentionally-retained',
        'temporary_resource_cleanup': 'verified', 'primary_failure_type': None,
        'cleanup_failures': [], 'uncertain_resources': [],
        'deployment_teardown': {'requested': delete, 'status': teardown},
        'deployment_state': {'path': 'deployment_state.json', 'size': len(state_raw),
                             'sha256': 'sha256:'+hashlib.sha256(state_raw).hexdigest()},
    }
    valid = (
        targets in (('infrastructure',), ('infrastructure', 'software')),
        not prepared.experiment.run.prepare_for_resume,
        prepared.experiment.run.required_prior_phase is None,
        is_int(receipt.get('schema_version')),
        isinstance(receipt.get('deployment_teardown', {}).get('requested'), bool),
        all(receipt.get(key) == value for key, value in expected.items()),
        state.get('kind') == 'ContinuumState', is_int(state.get('schema_version')),
        state.get('schema_version') == 3, state.get('deployment_id') == expected['run_id'],
        state.get('phase_completed') == targets[-1],
        state.get('resume_fingerprint') == prepared.resume_fingerprint,
    )
    if not all(valid):
        raise ValueError('fresh phase outcome, identity, state or cleanup differs')
    for role, filename in _fresh_network_artifacts(prepared.experiment):
        raw = _private_bytes(directory/filename)
        pin = {'path': filename, 'size': len(raw),
               'sha256': 'sha256:'+hashlib.sha256(raw).hexdigest()}
        native = json.loads(raw, object_pairs_hook=_strict_pairs)
        if (receipt.get(filename.removesuffix('.json')) != pin or not isinstance(native, dict)
            or not is_int(native.get('schema_version'))
            or native.get('schema_version') != 1
            or native.get('status') != 'complete'
            or role == 'infrastructure.replay_validation' and native.get('cleanup') != 'verified'):
            raise ValueError('fresh phase '+filename+' evidence differs')
    return receipt


def _observability_access_hints(experiment, plan, deployment):
    """Show scoped forwards for the admitted monitoring actions' actual controllers."""
    selections = tuple(selection for selection in experiment.software
                       if selection.descriptor.name == "observability")
    if not selections:
        return
    groups = software_action_groups(experiment, plan)
    bindings = {binding.vm_id: binding for binding in deployment.bindings}
    for selection in selections:
        owner = next(owner for owner in groups if owner.id == selection.id)
        controllers = dict.fromkeys(vm_id for entry in groups[owner]
                                    for vm_id in entry.action.vm_ids)
        for vm_id in controllers:
            controller = bindings[vm_id]
            for service, port in (("Grafana", 3000), ("Prometheus", 9090)):
                command = shlex.join((
                    "ssh", *scoped_ssh_options(deployment.known_hosts),
                    "-i", str(deployment.ssh_key), "-N", "-o", "ExitOnForwardFailure=yes",
                    "-L", f"127.0.0.1:{port}:{controller.ip}:{port}",
                    f"{guest_login_name(controller.name)}@{controller.ip}",
                ))
                logging.info("%s (%s): open http://127.0.0.1:%s after running:\n%s",
                             service, selection.id, port, command)


def _run_fresh_phase_experiment(experiment, prepared, admission_path, *, repo_root, attest_sshd,
                                run_id=None):
    """Execute admitted fresh infrastructure and optional software without a benchmark."""
    admission = _invocation(admission_path)
    _validate_pilot(experiment, prepared, admission)
    bundle = python_bootstrap.prepare_bundle(
        admission.guest_python_bundle, admission.guest_python_manifest,
    )
    scoped_ssh_options(admission.base_path / ".continuum/ssh/known_hosts")
    flannel = _software_flannel(experiment, admission)
    recipes = _base_recipes(experiment, prepared, admission, repo_root=repo_root)
    qemu_runtime.validate_request(experiment, base_recipes=recipes, repo_root=repo_root)
    declarations = tuple(image for phase in prepared.plan.phases
                         if phase.phase in prepared.plan.targets for image in phase.images)
    progress = _Progress()
    run_id, directory = run_id or uuid4(), None
    with ExitStack() as resources:
        try:
            transport, batch = None, None
            if declarations:
                transport = _enter_owned(resources, RegctlTransport(admission.regctl),
                                         "regctl", progress)
                batch = preflight_pinned_images(
                    declarations, transport, mode=experiment.run.registry_refresh,
                )
                require_cold_blob_budget(batch,
                                         max_declared_blob_bytes=admission.max_declared_blob_bytes)
                _preflight_registry(admission, prepared)
            launch = qemu_runtime.prepare(experiment, repo_root=repo_root, base_recipes=recipes,
                                          **_owner_options(admission))
            if launch.addresses != frozenset(admission.reserved_ips):
                raise ValueError("planned QEMU addresses differ from the admitted allocation")
            candidate = admission.evidence_root / run_id.hex
            candidate.mkdir(mode=0o700)
            try:
                if declarations:
                    validate_registry_invocation(candidate, run_id.hex, admission.registry_port)
            except (OSError, ValueError):
                candidate.rmdir()
                raise
            directory = candidate
            write_private_receipt(directory / "experiment_lock.json", prepared.serialized, "lock")
            _record_invocation(directory, admission)
            _validate_host(admission)
            with _producer_deployment(qemu_runtime.deploy(
                launch, bridge=admission.bridge, gateway=admission.gateway,
                reserved_ips=admission.reserved_ips, libvirt_uid=admission.libvirt_uid,
                base_installer=_base_installer(launch, directory, bundle, progress),
            ), progress) as deployment:
                try:
                    installations = _workload_python(bundle, deployment, directory, progress)
                    _run_phases(
                        experiment, prepared, admission, launch, deployment, directory, run_id,
                        transport, batch, flannel, attest_sshd, None, None, resources, progress,
                        installations, snapshot=True,
                    )
                except BaseException as exc:
                    progress.primary = exc
                # Includes Regctl: every temporary resource closes before success retention.
                resources.close()
                _raise_retained_failure(progress)
        except BaseException as exc:
            if progress.primary is None:
                progress.primary = exc
    _snapshot_final_replay(experiment, admission, directory, progress)
    if directory is None:
        if progress.primary is not None:
            raise progress.primary
        raise RuntimeError("phase leg did not allocate an invocation directory")
    temporary_failures = [name for name, _ in progress.cleanup_failures
                          if name in {"regctl", "registry", "forwards"}]
    temporary_uncertain = [name for name in progress.uncertain_resources
                           if name in {"regctl", "registry", "forwards"}]
    cleanup = "failed" if temporary_failures else "unverified" if temporary_uncertain else "verified"
    verified = progress.deployment_entered and not any(
        name.startswith("qemu") for name in progress.uncertain_resources
    )
    delete = experiment.provider.config["delete_on_exit"]
    result = PhaseLegCompletion(
        str(run_id), directory, "sha256:" + hashlib.sha256(prepared.serialized).hexdigest(),
        progress.phase, ("deleted" if delete else "intentionally-retained") if verified
        else "unverified", cleanup, progress.primary, tuple(progress.cleanup_failures),
        tuple(progress.uncertain_resources), targets=experiment.run.targets,
        delete_requested=delete, deployment_teardown=(
            "succeeded" if delete else "not_requested"
        ) if verified else "unverified",
    )
    try:
        state_path = directory / "deployment_state.json"
        state = None
        if state_path.is_file():
            raw = state_path.read_bytes()
            state = {"path": state_path.name, "size": len(raw),
                     "sha256": "sha256:" + hashlib.sha256(raw).hexdigest()}
        receipt = {
            **_leg_receipt(result), "kind": "ContinuumPhaseLeg",
            "requested_targets": result.targets,
            "deployment_teardown": {"requested": delete, "status": result.deployment_teardown},
            "deployment_state": state,
        }
        for _role, filename in _fresh_network_artifacts(experiment):
            key = filename.removesuffix('.json')
            try:
                raw = _private_bytes(directory / filename)
            except FileNotFoundError:
                if result.primary_failure is None:
                    raise
                receipt[key] = None
                receipt[key+"_missing"] = True
            else:
                receipt[key] = {
                    "path": filename, "size": len(raw),
                    "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
                }
        write_private_receipt(directory / "phase_leg.json", canonical_json(receipt) + b"\n",
                              "phase leg")
    except BaseException as exc:
        if result.primary_failure is None:
            result = replace(result, primary_failure=exc)
        else:
            logging.error("Could not publish failed phase-leg evidence")
    if result.primary_failure is not None or result.cleanup_failures or result.uncertain_resources:
        raise PhaseLegFailure(result) from result.primary_failure
    if (result.phase_completed == "software" and result.guests == "intentionally-retained"
            and result.cleanup == "verified"):
        _observability_access_hints(experiment, prepared.plan, deployment)
    return result


def _raise_retained_failure(progress):
    if progress.primary is not None:
        raise progress.primary
    if progress.cleanup_failures:
        raise PilotCleanupFailure(tuple(progress.cleanup_failures))
    if progress.uncertain_resources:
        raise RuntimeError("retained leg resource entry was uncertain")


@contextmanager
def _producer_deployment(manager, progress):
    """Deliver producer failures to rollback while retaining independent evidence."""
    entered = False
    try:
        with manager as deployment:
            entered = True
            progress.deployment_entered = True
            try:
                yield deployment
            except BaseException as exc:
                progress.primary = exc
                raise
    except BaseException as exc:
        # RUN rollback is best effort and logs failures. Its return cannot prove
        # complete teardown, so every failed producer records that uncertainty.
        progress.uncertain_resources.append("qemu-rollback" if entered else "qemu")
        if progress.primary is None:
            progress.primary = exc
        elif exc is not progress.primary:
            progress.cleanup_failures.append(("qemu-rollback", exc))
        raise


def _retained_plan(experiment, prepared, admission):
    qemu_runtime._validate_local_scope(experiment)
    options = experiment.provider.config
    producer = experiment.run.targets == ("infrastructure",)
    if (
        options["delete_on_exit"] or Path(options["base_path"]) != admission.base_path
        or experiment.benchmark is not None
        or sorted(module.descriptor.name for module in experiment.software)
        != sorted(_BASE_PLAYBOOKS)
        or (producer and (
            not experiment.run.prepare_for_resume or experiment.run.required_prior_phase is not None
        ))
        or (not producer and (
            experiment.run.targets != ("software",) or experiment.run.prepare_for_resume
            or experiment.run.required_prior_phase != "infrastructure"
        ))
    ):
        raise ValueError("retained pilot requires exact infrastructure preparation or software resume")
    _validate_stock_topology(experiment)
    # The original lock preserves full software intent even when only bases are prepared.
    phase, = (phase for phase in prepared.plan.phases if phase.phase == "software")
    images = phase.images
    if len(images) != 9:
        raise ValueError("retained pilot requires the exact nine stock software image pins")
    return producer, images


def _resume_software(
    experiment, prepared, admission, deployment, directory, run_id, transport, batch,
    flannel, attest_sshd, progress, repo_root, python_installations,
):
    declarations = prepared.plan.image_declarations
    vm_ids = tuple(sorted({vm_id for image in declarations for vm_id in image.target_vm_ids}))
    bound = {guest.vm_id: guest for guest in deployment.bindings}
    targets = {vm_id: bound[vm_id] for vm_id in vm_ids}
    # Loaded sshd policy attestation mutates guests; begin_attempt must precede this call.
    proofs = attest_sshd(deployment, vm_ids)
    with ExitStack() as inner:
        try:
            registry = _enter_registry(inner, admission, prepared, directory, run_id, progress)
            staged = stage_pinned_images(
                batch, registry, transport,
                max_declared_blob_bytes=admission.max_declared_blob_bytes,
            )
            forwards = _enter_owned(
                inner, registry_forwards(
                    registry, declarations, staged, targets, ssh_key=deployment.ssh_key,
                    known_hosts=deployment.known_hosts, ssh_admissions=proofs,
                ), "forwards", progress,
            )
            config = {
                "base": str(repo_root), "username": deployment.owners[0].login,
                "infrastructure": {"base_path": str(admission.base_path)},
                '_qemu_guard_check': deployment.guard_check,
            }
            runner = AnsibleRunner(config, (Machine("local", True),))
            execute_software(
                experiment, prepared.plan, deployment.bindings, runner,
                ssh_key=deployment.ssh_key, known_hosts=deployment.known_hosts,
                invocation_dir=directory, staged_images=staged, forwards=forwards,
                flannel_source=flannel,
                python_installations=_software_python(experiment, prepared, python_installations),
            )
            forwards.assert_live()
        except BaseException as exc:
            progress.primary = exc
    # Resources see normal independent exits. Fail inside retained admission so its
    # verified-exit callback cannot run when either execution or cleanup failed.
    _raise_retained_failure(progress)


def run_retained_leg(source, admission_path, *, repo_root, attest_sshd):
    """Execute only infra preparation or its single software continuation.

    Same source revision is an operator precondition. Receipts cannot establish
    code identity, live availability, retry authority, or benchmark reuse.
    """
    experiment = resolve_experiment(source)
    prepared = prepare_lock(experiment)
    return _run_retained_experiment(
        experiment, prepared, admission_path, repo_root=repo_root, attest_sshd=attest_sshd,
    )


def _run_retained_experiment(experiment, prepared, admission_path, *, repo_root, attest_sshd,
                             run_id=None, expected_state_sha256=None):
    """Consume the same resolved experiment and prepared lock used by admission routing."""
    software = experiment.run.targets == ("software",)
    admission = _invocation(admission_path, retained=software)
    producer, declarations = _retained_plan(experiment, prepared, admission)
    bundle = python_bootstrap.prepare_bundle(
        admission.guest_python_bundle, admission.guest_python_manifest,
    )
    scoped_ssh_options(admission.base_path / ".continuum/ssh/known_hosts")
    flannel = _software_flannel(experiment, admission)
    recipes = _base_recipes(experiment, prepared, admission, repo_root=repo_root)
    if producer:
        qemu_runtime.validate_request(experiment, base_recipes=recipes, repo_root=repo_root)
    progress = _Progress()
    run_id, directory = run_id or uuid4(), None
    with ExitStack() as outer:
        try:
            transport = _enter_owned(outer, RegctlTransport(admission.regctl), "regctl", progress)
            batch = preflight_pinned_images(
                declarations, transport, mode=experiment.run.registry_refresh,
            )
            require_cold_blob_budget(batch, max_declared_blob_bytes=admission.max_declared_blob_bytes)
            _preflight_registry(admission, prepared)
            launch = None
            if producer:
                launch = qemu_runtime.prepare(
                    experiment, repo_root=repo_root, base_recipes=recipes,
                    **_owner_options(admission),
                )
                if launch.addresses != frozenset(admission.reserved_ips):
                    raise ValueError("planned QEMU addresses differ from the admitted allocation")
            directory = admission.evidence_root / run_id.hex
            directory.mkdir(mode=0o700)
            validate_registry_invocation(directory, run_id.hex, admission.registry_port)
            write_private_receipt(directory / "experiment_lock.json", prepared.serialized, "lock")
            _record_invocation(directory, admission)
            _validate_host(admission)
            if producer:
                with _producer_deployment(
                    qemu_runtime.deploy(
                        launch, bridge=admission.bridge, gateway=admission.gateway,
                        reserved_ips=admission.reserved_ips, libvirt_uid=admission.libvirt_uid,
                        base_installer=_base_installer(launch, directory, bundle, progress),
                    ), progress,
                ) as deployment:
                    _snapshot_guest_trust(deployment, directory)
                    _workload_python(bundle, deployment, directory, progress)
                    state_args = (experiment, prepared, deployment.owners, deployment.allocations)
                    state = record_infrastructure(
                        *state_args, str(run_id), deployment.bindings, datetime.now(timezone.utc),
                    )
                    write_private_receipt(
                        admission.base_path / ".continuum/experiment_lock.json",
                        prepared.serialized, "lock",
                    )
                    _check_deployment(deployment)
                    write_state(*state_args, state)
                    _snapshot_retained_state(admission, directory)
                    progress.phase = state.phase_completed
            else:
                capacities = _admitted_capacities(experiment, admission)
                attempt, completed_state = None, None

                def finish():
                    complete_attempt(attempt, prepared, completed_state)

                with qemu_runtime.admit_retained(
                    experiment, capacities, repo_root=repo_root,
                    reserved_ips=admission.reserved_ips, on_verified_exit=finish,
                    **_owner_options(admission),
                ) as (state, deployment):
                    _check_expected_state(admission, expected_state_sha256)
                    _snapshot_guest_trust(deployment, directory)
                    progress.deployment_entered = True
                    progress.phase = state.phase_completed
                    python_installations = _workload_python(
                        bundle, deployment, directory, progress, verify_only=True,
                    )
                    attempt = begin_attempt(experiment, prepared, state, directory)
                    _resume_software(
                        experiment, prepared, admission, deployment, directory, run_id,
                        transport, batch, flannel, attest_sshd, progress, repo_root,
                        python_installations,
                    )
                    state_args = (experiment, prepared, deployment.owners, deployment.allocations)
                    _check_deployment(deployment)
                    completed_state = advance_state(
                        state, *state_args, "software", datetime.now(timezone.utc),
                    )
                    write_state(*state_args, completed_state)
                    _snapshot_retained_state(admission, directory)
                    progress.phase = completed_state.phase_completed
                    write_private_receipt(
                        admission.base_path / ".continuum/experiment_lock.json",
                        prepared.serialized, "lock",
                    )
        except BaseException as exc:
            if progress.primary is None:
                progress.primary = exc
    if directory is None:
        _raise_retained_failure(progress)
        raise RuntimeError("retained leg did not allocate evidence")
    cleanup = "verified"
    if progress.cleanup_failures:
        cleanup = "failed"
    elif progress.uncertain_resources or not progress.deployment_entered:
        cleanup = "unverified"
    result = RetainedLegCompletion(
        str(run_id), directory, "sha256:" + hashlib.sha256(prepared.serialized).hexdigest(),
        progress.phase, "intentionally-retained" if (
            progress.deployment_entered and "qemu-rollback" not in progress.uncertain_resources
        ) else "unverified",
        cleanup, progress.primary, tuple(progress.cleanup_failures), tuple(progress.uncertain_resources),
    )
    try:
        write_private_receipt(directory / "retained_leg.json", canonical_json({
            **_leg_receipt(result), "kind": "ContinuumRetainedLeg",
            "same_source_revision": result.same_source_revision,
            "deployment_state": (_state_snapshot_pin(directory)
                                 if (directory / 'deployment_state.json').exists() else None),
        }) + b"\n", "retained leg")
    except BaseException as exc:
        if result.primary_failure is None:
            result = replace(result, primary_failure=exc)
        else:
            logging.error("Could not publish failed retained-leg evidence")
    if result.primary_failure is not None or result.cleanup_failures or result.uncertain_resources:
        raise RetainedLegFailure(result) from result.primary_failure
    return result


def _retained_document(path):
    """Read exact canonical framework receipt bytes with the existing private reader."""
    raw = _private_bytes(path)
    value = json.loads(raw, object_pairs_hook=_strict_pairs)
    if not isinstance(value, dict) or canonical_json(value) + b"\n" != raw:
        raise ValueError(f"Expected a canonical retained receipt: {path}")
    return raw, value


def _state_snapshot_pin(directory):
    raw = _private_bytes(directory / 'deployment_state.json')
    return {'path': 'deployment_state.json', 'size': len(raw),
            'sha256': 'sha256:'+hashlib.sha256(raw).hexdigest()}


def _snapshot_retained_state(admission, directory):
    write_private_receipt(directory / 'deployment_state.json',
                          _private_bytes(admission.base_path / '.continuum/state.json'),
                          'deployment state snapshot')


def _check_expected_state(admission, expected):
    """Compare the runner predecessor inside the existing retained guest guard."""
    if expected is not None:
        raw = _private_bytes(admission.base_path / '.continuum/state.json')
        if expected != 'sha256:'+hashlib.sha256(raw).hexdigest():
            raise ValueError('retained predecessor state differs from runner handoff')


def read_retained_phase_result(directory, prepared, *, run_id):
    """Validate an immutable retained leg snapshot without touching live guests."""
    directory = Path(directory)
    if directory.resolve(strict=True) != directory:
        raise ValueError('retained phase result requires a canonical directory')
    _raw, receipt = _retained_document(directory / 'retained_leg.json')
    lock, _ = _retained_document(directory / 'experiment_lock.json')
    _state_raw, state = _retained_document(directory / 'deployment_state.json')
    expected = {
        'kind': 'ContinuumRetainedLeg', 'schema_version': 1,
        'run_id': str(UUID(str(run_id))),
        'lock_sha256': 'sha256:'+hashlib.sha256(prepared.serialized).hexdigest(),
        'phase_completed': prepared.experiment.run.targets[-1],
        'guests': 'intentionally-retained', 'temporary_resource_cleanup': 'verified',
        'primary_failure_type': None, 'cleanup_failures': [], 'uncertain_resources': [],
        'same_source_revision': 'operator-precondition',
        'deployment_state': _state_snapshot_pin(directory),
    }
    if (lock != prepared.serialized or receipt != expected
        or not is_int(receipt.get('schema_version'))
        or state.get('kind') != 'ContinuumState' or not is_int(state.get('schema_version'))
        or state.get('schema_version') != 3
        or state.get('phase_completed') != expected['phase_completed']
        or state.get('resume_fingerprint') != prepared.resume_fingerprint
        or prepared.experiment.provider.config['delete_on_exit'] is not False):
        raise ValueError('retained outcome, state snapshot, lock or cleanup differs')
    deployment_id = state.get('deployment_id')
    if not isinstance(deployment_id, str) or str(UUID(deployment_id)) != deployment_id:
        raise ValueError('retained snapshot lacks a deployment identity')
    if prepared.experiment.run.targets == ('infrastructure',):
        if deployment_id != expected['run_id'] or not prepared.experiment.run.prepare_for_resume:
            raise ValueError('retained infrastructure producer identity differs')
    elif prepared.experiment.run.targets != ('software',):
        raise ValueError('unsupported retained phase result')
    return receipt


def _admit_prior_software(experiment, prepared, state, admission, directory, images):
    """Bind one successful prior leg, never a latest result or historical retry grant."""
    root = admission.base_path / ".continuum"
    if any(os.path.lexists(root / name) for name in
           ("benchmark_attempt.json", "benchmark_attempt_completed.json")):
        raise ValueError("existing benchmark attempt requires separate recovery or reuse authority")
    lock, _document = _retained_document(root / "experiment_lock.json")
    state_raw, state_doc = _retained_document(root / "state.json")
    if (state_doc["phase_completed"] != "software"
        or state_doc["deployment_id"] != state.deployment_id
        or state_doc["resume_fingerprint"] != prepared.resume_fingerprint):
        raise ValueError("retained software predecessor changed")
    prior, _plan = load_lock(root / "experiment_lock.json")
    prior_prepared = prepare_lock(prior)
    if (prior_prepared.serialized != lock or prior.run.targets[-1:] != ("software",)
        or prior.provider.config["delete_on_exit"] is not False
        or prior_prepared.resume_fingerprint != prepared.resume_fingerprint):
        raise ValueError("retained lock does not describe compatible retained software")
    sha = lambda raw: "sha256:" + hashlib.sha256(raw).hexdigest()
    candidates = []
    entries = tuple(path for path in admission.evidence_root.iterdir()
                    if re.fullmatch(r"[0-9a-f]{32}", path.name))
    if len(entries) > 1024:
        raise ValueError("retained software evidence candidate bound exceeded")
    for source in entries:
        info = source.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != admission.uid
            or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError("unsafe retained software evidence directory")
        path = source / "experiment_lock.json"
        if not path.exists() or _private_bytes(path) != lock:
            continue
        for filename in ("retained_leg.json", "phase_leg.json"):
            path = source / filename
            if not os.path.lexists(path):
                continue
            raw, receipt = _retained_document(path)
            expected = {
                "schema_version": 1, "run_id": str(UUID(hex=source.name)),
                "lock_sha256": sha(lock), "phase_completed": "software",
                "guests": "intentionally-retained", "temporary_resource_cleanup": "verified",
                "primary_failure_type": None, "cleanup_failures": [], "uncertain_resources": [],
            }
            if (not is_int(receipt.get("schema_version"))
                or any(receipt.get(key) != value for key, value in expected.items())):
                continue
            copies = {"software_leg.json": raw}
            if filename == "phase_leg.json":
                network_fields = {filename.removesuffix('.json')
                                  for _role, filename in _fresh_network_artifacts(experiment)}
                if (set(receipt) != set(expected) | {
                        "kind", "requested_targets", "deployment_teardown", "deployment_state"}
                        | network_fields
                    or receipt["kind"] != "ContinuumPhaseLeg"
                    or receipt["requested_targets"] != ["infrastructure", "software"]
                    or receipt["deployment_teardown"] != {"requested": False, "status": "not_requested"}
                    or receipt["deployment_teardown"]["requested"] is not False
                    or receipt["run_id"] != state.deployment_id
                    or any(os.path.lexists(root / name) for name in
                           ("phase_attempt.json", "phase_attempt_completed.json"))):
                    raise ValueError("fresh software predecessor evidence differs")
                snapshot = _private_bytes(source / "deployment_state.json")
                if (snapshot != state_raw or receipt["deployment_state"] != {
                    "path": "deployment_state.json", "size": len(snapshot), "sha256": sha(snapshot),
                }):
                    raise ValueError("fresh software predecessor snapshot differs")
                copies["software_state.json"] = snapshot
                for role, filename in _fresh_network_artifacts(experiment):
                    network_raw, network = _retained_document(source / filename)
                    if (not is_int(network.get("schema_version"))
                        or network["schema_version"] != 1 or network.get("status") != "complete"
                        or role == 'infrastructure.replay_validation'
                        and network.get('cleanup') != 'verified'
                        or receipt[filename.removesuffix('.json')] != {
                            "path": filename, "size": len(network_raw),
                            "sha256": sha(network_raw)}
                        or network_raw != _private_bytes(root / filename)):
                        raise ValueError("fresh software network predecessor differs")
                    copies['software_'+filename] = network_raw
            else:
                if _fresh_network_artifacts(experiment):
                    raise ValueError("shaped benchmark continuation requires a fresh software seed")
                _retained_plan(prior, prior_prepared, admission)
                if (set(receipt) != set(expected) | {"kind", "same_source_revision", "deployment_state"}
                    or receipt["kind"] != "ContinuumRetainedLeg"
                    or receipt["same_source_revision"] != "operator-precondition"):
                    raise ValueError("software predecessor leg receipt differs")
                snapshot = _private_bytes(source / 'deployment_state.json')
                if snapshot != state_raw or receipt['deployment_state'] != _state_snapshot_pin(source):
                    raise ValueError('retained software state snapshot differs')
                copies['software_state.json'] = snapshot
                started_raw, started = _retained_document(root / "phase_attempt.json")
                completed_raw, completed = _retained_document(root / "phase_attempt_completed.json")
                previous_lock = _private_bytes(source / "predecessor_lock.json")
                previous_state = _private_bytes(source / "predecessor_state.json")
                expected_started = {
                    "kind": "ContinuumPhaseAttempt", "schema_version": 1, "status": "started",
                    "deployment_id": state.deployment_id, "phase": "software",
                    "resume_fingerprint": prepared.resume_fingerprint,
                    "predecessor_lock_sha256": sha(previous_lock),
                    "predecessor_state_sha256": sha(previous_state),
                    "intended_lock_sha256": sha(lock), "same_source_revision": "operator-precondition",
                }
                expected_completed = {
                    "kind": "ContinuumPhaseAttemptCompletion", "schema_version": 1,
                    "status": "completed", "started_sha256": sha(started_raw),
                    "deployment_id": state.deployment_id, "phase": "software",
                    "resume_fingerprint": prepared.resume_fingerprint,
                    "lock_sha256": sha(lock), "state_sha256": sha(state_raw),
                }
                if (set(started) != set(expected_started) | {"attempt_id"}
                    or str(UUID(started["attempt_id"])) != started["attempt_id"]
                    or not is_int(started["schema_version"])
                    or any(started.get(key) != value for key, value in expected_started.items())
                    or not is_int(completed.get("schema_version"))
                    or completed != expected_completed):
                    raise ValueError("software predecessor attempt is incomplete or mismatched")
                copies.update(software_attempt=started_raw, software_attempt_completed=completed_raw,
                              software_predecessor_lock=previous_lock,
                              software_predecessor_state=previous_state)
            candidates.append((source, raw, copies))
    if len(candidates) != 1:
        raise ValueError("requires one exact successful retained software evidence directory")
    source, raw, copies = candidates[0]
    output = directory / "retained"
    output.mkdir(mode=0o700)
    for name, contents in copies.items():
        write_private_receipt(output / (name if name.endswith(".json") else name + ".json"),
                              contents, "retained software predecessor")
    if (lock != _private_bytes(root / "experiment_lock.json")
        or state_raw != _private_bytes(root / "state.json")):
        raise ValueError("software predecessor changed while preserving evidence")
    return RetainedSoftwareEvidence(prior_prepared, state, source, sha(raw), images,
                                    f"127.0.0.1:{admission.registry_port}",
                                    admission.registry_namespace)


def _retained_network_bytes(admission, directory):
    """Recheck the authenticated copied seed against its unchanged workspace baseline."""
    raw = _private_bytes(directory / "retained/software_network_validation.json")
    if raw != _private_bytes(admission.base_path / ".continuum/network_validation.json"):
        raise ValueError("retained network predecessor changed")
    return raw


def _retained_artifacts(directory, *, network_required=False):
    paths = [directory / name for name in ("predecessor_lock.json", "predecessor_state.json")]
    paths.extend(directory.glob("python-vm-*.json"))
    for name in ("retained", "software"):
        paths.extend(path for path in (directory / name).rglob("*") if path.is_file())
    required = (("retained.network_validation", "retained_network_validation.json"),
                ("retained.retained.software_network_validation.json",
                 "retained/software_network_validation.json")) if network_required else ()
    required_paths = {path for _role, path in required}
    return (*_trust_artifacts(directory, required=True), *required,
            *(("retained." + path.relative_to(directory).as_posix().replace("/", "."),
                        path.relative_to(directory).as_posix())
                       for path in sorted(paths) if path.is_file()
                       and path.relative_to(directory).as_posix() not in required_paths))


def _run_retained_benchmark(experiment, prepared, admission_path, *, repo_root, attest_sshd,
                            run_benchmark=None, finalize_result=None, benchmark_success_type=None,
                            run_id=None, expected_state_sha256=None, benchmark_runtime=None):
    """Execute one software-to-benchmark continuation with independent guarded cleanup."""
    from modules.runtime_dispatch import load_benchmark_runtime  # pylint: disable=import-outside-toplevel
    from modules.benchmarks.execution import BenchmarkExecution  # pylint: disable=import-outside-toplevel

    network_required = bool(_fresh_network_artifacts(experiment))
    runtime = benchmark_runtime or load_benchmark_runtime(prepared, repo_root=repo_root)
    runtimes = retained_runtimes(experiment, prepared.plan, repo_root=repo_root)
    if run_benchmark is None:
        run_benchmark, finalize_result = runtime.run_benchmark, runtime.finalize_result
        benchmark_success_type = BenchmarkExecution
    if not isinstance(benchmark_success_type, type) or benchmark_success_type.__module__ == "builtins":
        raise ValueError("pilot requires a concrete benchmark success result type")
    admission = _invocation(admission_path, retained=True)
    qemu_runtime._validate_local_scope(experiment)
    if (experiment.run.prepare_for_resume or experiment.run.required_prior_phase != "software"
        or Path(experiment.provider.config["base_path"]) != admission.base_path
        or prepared.experiment is not experiment or prepared.plan.targets != ("benchmark",)):
        raise ValueError("benchmark continuation requires exact retained software")
    bundle = python_bootstrap.prepare_bundle(admission.guest_python_bundle, admission.guest_python_manifest)
    flannel = _software_flannel(experiment, admission)
    progress, run_id, directory = _Progress(), run_id or uuid4(), None
    delete = experiment.provider.config["delete_on_exit"]
    teardown_status = "not_started" if delete else "not_requested"
    attempt, completed_state = None, None

    def guarded_exit(verified, failure, teardown):
        nonlocal teardown_status
        if failure is not None and progress.primary is None:
            progress.primary = failure
        if not verified:
            progress.uncertain_resources.append("retained-identity")
        if attempt is None:
            return
        if delete:
            try:
                teardown()
                teardown_status = "succeeded"
            except BaseException as exc:
                teardown_status = "failed"
                progress.cleanup_failures.append(("qemu", exc))
        if (verified and progress.primary is None and not progress.cleanup_failures
            and not progress.uncertain_resources and completed_state is not None):
            try:
                path = complete_attempt(attempt, prepared, completed_state)
                write_private_receipt(directory / "retained/benchmark_attempt_completed.json",
                                      _private_bytes(path), "benchmark attempt snapshot")
            except BaseException as exc:
                progress.primary = exc

    with ExitStack() as resources:
        try:
            transport = _enter_owned(resources, RegctlTransport(admission.regctl), "regctl", progress)
            software, = (phase for phase in prepared.plan.phases if phase.phase == "software")
            benchmark, = (phase for phase in prepared.plan.phases if phase.phase == "benchmark")
            software_images = preflight_pinned_images(software.images, transport,
                                                      mode=experiment.run.registry_refresh)
            declarations = (*software.images, *benchmark.images)
            batch = preflight_pinned_images(declarations, transport,
                                            mode=experiment.run.registry_refresh)
            require_cold_blob_budget(batch, max_declared_blob_bytes=admission.max_declared_blob_bytes)
            _preflight_registry(admission, prepared)
            directory = admission.evidence_root / run_id.hex
            directory.mkdir(mode=0o700)
            validate_registry_invocation(directory, run_id.hex, admission.registry_port)
            write_private_receipt(directory / "experiment_lock.json", prepared.serialized, "lock")
            _record_invocation(directory, admission)
            _validate_host(admission)
            capacities = _admitted_capacities(experiment, admission)
            with qemu_runtime.admit_retained(
                experiment, capacities, repo_root=repo_root, reserved_ips=admission.reserved_ips,
                on_guarded_exit=guarded_exit,
                **_owner_options(admission),
            ) as (state, deployment):
                _check_expected_state(admission, expected_state_sha256)
                _snapshot_guest_trust(deployment, directory)
                progress.deployment_entered, progress.phase = True, state.phase_completed
                try:
                    prior = _admit_prior_software(experiment, prepared, state, admission,
                                                  directory, software_images)
                    network_baseline = None
                    network_capture = None
                    if network_required:
                        network_baseline = _retained_network_bytes(admission, directory)
                        launch = qemu_runtime._plan_guests(
                            experiment, capacities, repo_root, deployment.owners[0].login)
                        verify_retained_links(launch, deployment, network_baseline,
                                              directory / "retained_network_validation.json")
                        network_capture = _private_bytes(
                            directory / "retained_network_validation.json")
                    _workload_python(bundle, deployment, directory, progress, verify_only=True)
                    config = {"base": str(repo_root), "username": deployment.owners[0].login,
                              "infrastructure": {"base_path": str(admission.base_path)},
                              "ssh_pinned_host_keys": True,
                              "ssh_known_hosts_file": str(deployment.known_hosts)}
                    config['_qemu_guard_check'] = deployment.guard_check
                    runner = AnsibleRunner(config, (Machine("local", True),))
                    verify_retained_software(
                        experiment, prepared.plan, deployment.bindings, runner,
                        ssh_key=deployment.ssh_key, known_hosts=deployment.known_hosts,
                        invocation_dir=directory, prior_evidence=prior, runtimes=runtimes,
                        flannel_source=flannel,
                    )
                    prior_lock_path = admission.base_path / ".continuum/experiment_lock.json"
                    if _private_bytes(prior_lock_path) != prior.prior.serialized:
                        raise ValueError("software predecessor lock changed during verification")
                    if (network_baseline is not None
                        and network_baseline != _retained_network_bytes(admission, directory)):
                        raise ValueError("network predecessor changed during verification")
                    attempt = begin_attempt(experiment, prepared, state, directory)
                    write_private_receipt(directory / "retained/benchmark_attempt.json",
                                          attempt.serialized, "benchmark attempt snapshot")
                    ids = tuple(sorted({i for image in declarations for i in image.target_vm_ids}))
                    targets = {guest.vm_id: guest for guest in deployment.bindings if guest.vm_id in ids}
                    proofs = attest_sshd(deployment, ids)
                    registry = _enter_registry(
                        resources, admission, prepared, directory, run_id, progress)
                    staged = stage_pinned_images(batch, registry, transport,
                                max_declared_blob_bytes=admission.max_declared_blob_bytes)
                    forwards = _enter_owned(resources, registry_forwards(
                        registry, declarations, staged, targets, ssh_key=deployment.ssh_key,
                        known_hosts=deployment.known_hosts, ssh_admissions=proofs,
                    ), "forwards", progress)
                    result = run_benchmark(experiment, prepared.plan, deployment, runner,
                                           staged, forwards, directory)
                    if type(result) is not benchmark_success_type:
                        raise ValueError("benchmark did not return the admitted success result type")
                    _check_deployment(deployment)
                    progress.benchmark = result
                    if result.status != "succeeded" or result.cleanup != "succeeded":
                        raise ValueError("benchmark did not complete with verified workload cleanup")
                    if (network_capture is not None and network_capture != _private_bytes(
                            directory / "retained_network_validation.json")):
                        raise ValueError("required retained network evidence changed")
                    if (network_baseline is not None
                        and network_baseline != _retained_network_bytes(admission, directory)):
                        raise ValueError("required predecessor network evidence changed")
                    completed_state = advance_state(state, experiment, prepared, deployment.owners,
                        deployment.allocations, "benchmark", datetime.now(timezone.utc))
                    write_state(experiment, prepared, deployment.owners, deployment.allocations,
                                completed_state)
                    progress.phase = completed_state.phase_completed
                    write_private_receipt(admission.base_path / ".continuum/experiment_lock.json",
                                          prepared.serialized, "lock")
                except BaseException as exc:
                    progress.primary = exc
                finally:
                    resources.close()
                _raise_retained_failure(progress)
        except BaseException as exc:
            if progress.primary is None:
                progress.primary = exc
    if directory is None:
        _raise_retained_failure(progress)
        raise RuntimeError("benchmark continuation did not allocate evidence")
    cleanup = "failed" if progress.cleanup_failures else "unverified" if (
        progress.uncertain_resources or not progress.deployment_entered
    ) else "verified"
    failure = progress.primary
    if failure is None and progress.cleanup_failures:
        failure = progress.cleanup_failures[0][1] if len(progress.cleanup_failures) == 1 else (
            PilotCleanupFailure(tuple(progress.cleanup_failures))
        )
    try:
        transaction = directory / "retained"
        transaction.mkdir(mode=0o700, exist_ok=True)
        write_private_receipt(transaction / "transaction.json", canonical_json({
            "delete_requested": delete, "deployment_teardown": teardown_status,
            "attempt_armed": attempt is not None, "phase_completed": progress.phase,
            "primary_failure_type": type(progress.primary).__name__ if progress.primary else None,
            "cleanup_failures": [{"resource": name, "failure_type": type(exc).__name__}
                                 for name, exc in progress.cleanup_failures],
            "uncertain_resources": progress.uncertain_resources,
        }) + b"\n", "retained benchmark transaction")
        record = PilotCompletion(str(run_id), directory,
            "sha256:" + hashlib.sha256(prepared.serialized).hexdigest(), progress.phase,
            progress.benchmark, cleanup, progress.primary, tuple(progress.cleanup_failures),
            tuple(progress.uncertain_resources), delete, teardown_status,
            _retained_artifacts(directory, network_required=network_required))
        path = finalize_result(record)
    except BaseException as exc:
        if failure is not None:
            failure.add_note(f"Retained benchmark evidence finalization failed: {exc!r}")
            raise failure from exc
        raise
    if failure is not None:
        raise failure
    return path
