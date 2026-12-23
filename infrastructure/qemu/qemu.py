"""\
Create and use QEMU Vms
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
from ipaddress import IPv4Address
import json
import logging
import math
import os
from pathlib import Path
import re
import shlex
import sys
from threading import BoundedSemaphore
import time
from types import MappingProxyType
from xml.etree import ElementTree

import yaml
from jinja2 import Environment, StrictUndefined, TemplateError

from infrastructure import ansible
from infrastructure import machine as m
from infrastructure import network, orchestration_schema
from input.configuration import config_access
from input.configuration.runtime_receipt import canonical_json
from modules.infrastructure.qemu.placement import Placement
from modules.infrastructure.qemu.guest_images import guest_image

from . import generate, host_cache_helper

_CACHE_PROTOCOL = host_cache_helper.PROTOCOL
_SYNTHETIC_NONZERO_MARKER = "Command exited with non-zero return code"
_BASE_SHUTDOWN_ATTEMPTS = 12
_BASE_SHUTDOWN_INTERVAL_SECONDS = 5
# Relative file fingerprints for the reviewed common and stock Kubernetes recipes.
# In these source sets, continuum_repo_root only locates controller-side files.
_RELOCATABLE_BASE_SOURCES = frozenset({
    "0e8f20cbfba1d98e5c3cbe20b77bfd51254901555fc59fe16da79086962b7022",  # common only
    "864a27756c4098d0d04c105b2a111470d765a99afb2633a8a2d456e85fd42019",  # Kubernetes 1.27
    "f0dd2310753a40221bf9c68ad2f950170802f6b66f0dd2da0c25cb55cb1ed782",  # Kubernetes 1.35
    "feded99ffca4ca77dc365df71b786b7f9a98569bd169532953b859862f8c3691",  # 1.35 shared registry
    "c27a4c593e42a741b87f12f0430ade47c9ecaac1ac77f16bd403b1d47c514ff2",  # 1.27 with CDN fallback
    "d5a66b677b2773f8d7653a5285f55fe57974da72b60ebac0f5244e67dfba33dd",  # 1.35 with CDN fallback
})


def _load_host_cache_helper_source():
    """Load the exact standalone helper source shipped beside this module."""
    helper_path = os.path.join(os.path.dirname(__file__), "host_cache_helper.py")
    with open(helper_path, "r", encoding="utf-8") as filep:
        return filep.read()


_HOST_CACHE_HELPER_SOURCE = _load_host_cache_helper_source()


def _delete_local_path(path):
    """Best-effort local cleanup retained for the OS-image cache path."""
    if os.path.exists(path):
        os.remove(path)


def _base_image_metadata_path(config, raw_base_name):
    """Return the cache metadata path for one raw base image name."""
    return os.path.join(
        config["infrastructure"]["base_path"],
        ".continuum/images/%s.meta.json" % (raw_base_name),
    )


def _base_image_paths(config, raw_base_name):
    """Return the exact owner-local paths associated with one base image."""
    base_path = config["infrastructure"]["base_path"]
    images_path = os.path.join(base_path, ".continuum", "images")
    return {
        "metadata": _base_image_metadata_path(config, raw_base_name),
        "image": os.path.join(images_path, "%s.qcow2" % (raw_base_name,)),
        "cloud_init": os.path.join(images_path, "user_data_%s.img" % (raw_base_name,)),
        "user_data": os.path.join(
            base_path,
            ".continuum",
            "user_data_%s.yml" % (raw_base_name,),
        ),
    }


def _owner_process(machine, config, command):
    """Run one flat argv command on its physical owner without a shell."""
    if machine.is_local:
        return machine.process(config, command)
    remote_command = [shlex.quote(argument) for argument in command]
    return machine.process(config, remote_command, ssh=machine.name, ssh_key=False)


def _single_process_result(results, operation):
    """Require one unambiguous successful Machine.process result."""
    validated = _validated_process_results(results, 1, operation)
    output, error = validated[0]
    if error:
        raise RuntimeError("%s failed: %s" % (operation, "\n".join(map(str, error))))
    return output


def _validated_process_results(results, expected_count, operation):
    """Validate result shape/count and reject every synthetic nonzero marker."""
    if not isinstance(results, list) or len(results) != expected_count:
        raise RuntimeError("%s failed: expected %s process result(s)" % (operation, expected_count))
    validated = []
    for result in results:
        if not isinstance(result, (list, tuple)) or len(result) != 2:
            raise RuntimeError("%s failed: malformed process result" % (operation,))
        output, error = result
        if not isinstance(output, list) or not isinstance(error, list):
            raise RuntimeError("%s failed: malformed process output" % (operation,))
        if any(_SYNTHETIC_NONZERO_MARKER in str(line) for line in error):
            details = "\n".join(str(line) for line in error
                                if _SYNTHETIC_NONZERO_MARKER not in str(line))
            raise RuntimeError("%s failed: command returned nonzero%s" %
                               (operation, ": " + details if details else ""))
        validated.append((output, error))
    return validated


def _host_cache_operation(machine, config, operation, arguments, response_keys):
    """Execute one strict cache-helper protocol operation on an owning host."""
    command = ["python3", "-c", _HOST_CACHE_HELPER_SOURCE, operation]
    command.extend(arguments)
    output = _single_process_result(
        _owner_process(machine, config, command),
        "QEMU cache %s on %s" % (operation, machine.name),
    )
    if len(output) != 1:
        raise RuntimeError(
            "QEMU cache %s on %s failed: expected one protocol response" % (operation, machine.name)
        )
    try:
        response = json.loads(output[0])
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "QEMU cache %s on %s failed: malformed protocol response" % (operation, machine.name)
        ) from exc
    if not isinstance(response, dict) or set(response) not in response_keys:
        raise RuntimeError(
            "QEMU cache %s on %s failed: malformed protocol mapping" % (operation, machine.name)
        )
    if response.get("protocol") != _CACHE_PROTOCOL:
        raise RuntimeError(
            "QEMU cache %s on %s failed: protocol mismatch" % (operation, machine.name)
        )
    return response


def _cleanup_base_image_cache(machine, config, raw_base_name):
    """Remove one invalid owner's exact cache files, ready metadata first."""
    paths = _base_image_paths(config, raw_base_name)
    response = _host_cache_operation(
        machine,
        config,
        "cleanup",
        [paths["metadata"], paths["image"], paths["cloud_init"]],
        ({"protocol", "status"},),
    )
    if response["status"] != "ok":
        raise RuntimeError("QEMU cache cleanup on %s did not succeed" % (machine.name,))


def _invalidate_base_image_marker(machine, config, raw_base_name):
    """Remove one participating owner's marker before its cache can be modified."""
    response = _host_cache_operation(
        machine,
        config,
        "invalidate",
        [_base_image_metadata_path(config, raw_base_name)],
        ({"protocol", "status"},),
    )
    if response["status"] != "ok":
        raise RuntimeError("QEMU cache invalidation on %s did not succeed" % (machine.name,))


def _confirm_base_vms_stopped(config, selected_entries):
    """Boundedly confirm selected transient domains are absent from system libvirt."""
    owners = []
    for machine, _raw_base_name, _normalized_name, _invalid_reason in selected_entries:
        if all(machine is not owner for owner in owners):
            owners.append(machine)

    for machine in owners:
        selected_names = {
            raw_base_name
            for owner, raw_base_name, _normalized_name, _invalid_reason in selected_entries
            if owner is machine
        }
        command = [
            "virsh",
            "--connect",
            "qemu:///system",
            "list",
            "--all",
            "--name",
        ]
        for attempt in range(_BASE_SHUTDOWN_ATTEMPTS):
            output = _single_process_result(
                _owner_process(machine, config, command),
                "base VM shutdown confirmation on %s" % (machine.name,),
            )
            if all(isinstance(name, str) for name in output) and selected_names.isdisjoint(output):
                break
            if attempt + 1 < _BASE_SHUTDOWN_ATTEMPTS:
                time.sleep(_BASE_SHUTDOWN_INTERVAL_SECONDS)
        else:
            raise RuntimeError(
                "Base VM shutdown on %s was not confirmed after %s attempts"
                % (machine.name, _BASE_SHUTDOWN_ATTEMPTS)
            )


def _select_base_image_rebuilds(config, machines, timezone=None, *, expected_by_slot=None):
    """Validate owners, invalidate every participant, then clean invalid caches."""
    timezone = _controller_timezone() if timezone is None else timezone
    # Complete controller-side recipe validation before touching any owner marker.
    recipes = [
        (
            machine, raw_name,
            _expected_base_image_metadata(config, machines, raw_name, timezone=timezone)
            if expected_by_slot is None else expected_by_slot[raw_name],
        )
        for machine in machines
        for raw_name in machine.base_names
    ]
    cache_entries = []
    rebuild_names = []
    for machine, raw_base_name, expected in recipes:
        normalized_name = orchestration_schema.normalized_base_name(raw_base_name)
        invalid_reason = _base_image_cache_invalid_reason(
            config,
            machines,
            raw_base_name,
            machine=machine,
            expected=expected,
        )
        cache_entries.append((machine, raw_base_name, normalized_name, invalid_reason))
        if invalid_reason and normalized_name not in rebuild_names:
            rebuild_names.append(normalized_name)

    selected_entries = [entry for entry in cache_entries if entry[2] in rebuild_names]
    for machine, raw_base_name, _normalized_name, _invalid_reason in selected_entries:
        _invalidate_base_image_marker(machine, config, raw_base_name)

    for machine, raw_base_name, _normalized_name, invalid_reason in selected_entries:
        if not invalid_reason:
            continue
        logging.info(
            "Cached base image is invalid on %s (%s); removing and rebuilding: %s",
            machine.name,
            invalid_reason,
            _base_image_paths(config, raw_base_name)["image"],
        )
        _cleanup_base_image_cache(machine, config, raw_base_name)
    return rebuild_names, selected_entries


def _base_install_playbooks_for_base_names(config, machines, normalized_base_names):
    """Return required base-image install playbooks for the selected base names.

    QEMU infra-only resume still uses generic base names such as ``base0_user``.
    Those names do not encode a tier, so planner-level tier detection skips the
    resource-manager base install playbook. Infer cloud/edge intent from the
    machine schedule in that compatibility path so retained infra-only runs can
    still bake orchestrator prerequisites into shared base images.
    """
    from resource_manager import plans as rm_plans

    try:
        playbooks = rm_plans.build_base_image_playbooks(config, normalized_base_names)
    except (KeyError, TypeError, ValueError):
        playbooks = []

    try:
        infra_only = config_access.infra_only(config)
    except (KeyError, TypeError, ValueError):
        infra_only = False

    try:
        prepare_for_resume = infra_only and config_access.prepare_for_resume_enabled(config)
    except (KeyError, TypeError, ValueError):
        prepare_for_resume = False

    rm_module = config.get("module", {}).get("resource_manager")
    if not prepare_for_resume or not rm_module:
        return playbooks

    normalized_set = set(normalized_base_names)
    for machine in machines:
        for raw_base_name in getattr(machine, "base_names", []):
            normalized_name = orchestration_schema.normalized_base_name(raw_base_name)
            if normalized_name not in normalized_set:
                continue
            if orchestration_schema.tier_from_base_name(normalized_name) is not None:
                continue

            for tier, count in (
                ("cloud", getattr(machine, "cloud_controller", 0) + getattr(machine, "clouds", 0)),
                ("edge", getattr(machine, "edges", 0)),
            ):
                if count <= 0:
                    continue
                if not hasattr(rm_module, "base_install_playbook"):
                    logging.error(
                        "Resource manager %s does not define base_install_playbook()",
                        config_access.orchestrator_name(config),
                    )
                    sys.exit(1)
                playbook = rm_module.base_install_playbook(config, tier)
                if playbook and playbook not in playbooks:
                    playbooks.append(playbook)

    return playbooks


def _common_base_install_hosts_for_base_names(normalized_base_names):
    """Return the inventory host pattern for common setup on rebuilt base VMs."""
    groups = []
    for normalized_name in normalized_base_names:
        tier = orchestration_schema.tier_from_base_name(normalized_name)
        if tier is None:
            return "base"
        group = "base_%s" % (tier)
        if group not in groups:
            groups.append(group)

    return ":".join(groups) if groups else "base"


def _repo_path(config, path):
    """Return an absolute path for one repository-relative path."""
    if os.path.isabs(path):
        return path
    return os.path.join(config.get("base", "."), path)


def _role_path(config, role_name):
    """Resolve an Ansible role name using this repo's configured role roots."""
    if os.path.isabs(role_name):
        return role_name if os.path.isdir(role_name) else None

    role_roots = (
        "roles/resource_manager",
        "roles/infrastructure",
        "roles/application",
        "roles",
    )
    for root in role_roots:
        candidate = _repo_path(config, os.path.join(root, role_name))
        if os.path.isdir(candidate):
            return candidate
    return None


def _playbook_role_names(config, playbook):
    """Return role names referenced directly by an Ansible playbook."""
    playbook_path = _repo_path(config, playbook)
    data = _recipe_yaml(playbook_path)
    if not isinstance(data, list) or not data or not all(isinstance(play, dict) for play in data):
        raise RuntimeError("Invalid QEMU base playbook %s: expected plays" % playbook_path)

    role_names = []
    for play in data:
        roles = play.get("roles", [])
        if not isinstance(roles, list):
            raise RuntimeError("Invalid QEMU base playbook roles: %s" % playbook_path)
        for role in roles:
            role_name = role if isinstance(role, str) else None
            if isinstance(role, dict):
                role_name = role.get("role")
            if not isinstance(role_name, str) or not role_name or "{{" in role_name:
                raise RuntimeError("QEMU base playbook requires literal roles: %s" % playbook_path)
            role_names.append(role_name)
    return role_names


def _file_digest(path):
    """Return a stable digest for one file."""
    hasher = hashlib.sha256()
    with open(path, "rb") as filep:
        while True:
            chunk = filep.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _files_under(path, exclude_git=False):
    """Return all regular files under one file or directory path."""
    if os.path.isfile(path):
        return [path]
    files = []
    for root, _dirs, filenames in os.walk(path):
        if exclude_git:
            _dirs[:] = [name for name in _dirs if name != ".git"]
        for filename in filenames:
            if exclude_git and filename == ".git":
                continue
            files.append(os.path.join(root, filename))
    return files


def _recipe_yaml(path):
    """Read one static recipe document without interpreting Ansible tasks."""
    try:
        with open(path, "r", encoding="utf-8") as filep:
            return yaml.safe_load(filep)
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError("Cannot read QEMU base recipe %s: %s" % (path, exc)) from exc


def _literal_role_includes(value):
    """Yield literal included roles and their explicit task vars, including blocks."""
    if isinstance(value, list):
        for item in value:
            yield from _literal_role_includes(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in ("include_role", "import_role", "ansible.builtin.include_role",
                       "ansible.builtin.import_role"):
                name = item.get("name") if isinstance(item, dict) else item
                if not isinstance(name, str) or not name or "{{" in name:
                    raise RuntimeError("QEMU base cache requires literal included role names")
                yield name, value.get("vars", {})
            elif key in ("block", "rescue", "always"):
                yield from _literal_role_includes(item)


def _validate_base_role_sources(path):
    """Reject damaged selected static role sources before cache mutation."""
    # These shipped base roles consume variables supplied by their defaults.
    # Defaults are optional for arbitrary Ansible roles, not for these recipes.
    if os.path.basename(path) in {
        "netperf", "mahimahi", "k8s_prereqs", "containerd_setup", "mosquitto",
        "k8s_binary_override", "kubecontrol_node", "kubeedge_prereqs", "docker_setup",
        "endpoint_prereqs", "endpoint_runtime",
    }:
        _recipe_yaml(os.path.join(path, "defaults", "main.yml"))
    entrypoint = os.path.join(path, "tasks", "main.yml")
    if not os.path.isfile(entrypoint) and os.path.isfile(entrypoint[:-3] + "yaml"):
        entrypoint = entrypoint[:-3] + "yaml"
    tasks = _recipe_yaml(entrypoint)
    if not isinstance(tasks, list) or not all(isinstance(task, dict) for task in tasks):
        raise RuntimeError("Invalid QEMU base role tasks: %s" % entrypoint)
    for source in _files_under(path):
        section = os.path.relpath(source, path).split(os.sep)[0]
        if section not in ("tasks", "handlers", "defaults", "vars", "meta"):
            continue
        if source.endswith((".yml", ".yaml")):
            value = _recipe_yaml(source)
            expected = list if section in ("tasks", "handlers") else dict
            if value is not None and not isinstance(value, expected):
                raise RuntimeError("Invalid QEMU base role YAML shape: %s" % source)
            if isinstance(value, list) and not all(isinstance(task, dict) for task in value):
                raise RuntimeError("Invalid QEMU base role task shape: %s" % source)


# This reviewed coordinator-preparation role deliberately fetches and exports an
# external source tree. Admit its exact implementation rather than broadening the
# generic recipe language to arbitrary delegation, lookups and dynamic copy paths.
_CANONICAL_MAHIMAHI_FILES = {
    'tasks/main.yml': '2e9aff5e5477bf112cdf1bb6ecd2ac2e3975913dd3b945506e048b26770b8bc1',
    'tasks/source.yml': '9a1227256cdbcb9d35b96a27d55a9d9f29ed69ad5da009c93c02c9d7c2cb936c',
    'defaults/main.yml': 'f9371e409ce241e3f4461e8454257ff1d1efc12f03858ad491761f2622387798',
    'files/packet-match-stack.patch':
        'ac34c7fee63ab89faab14d1b9729777e020393554802403c2ed19bf1279478d5',
}
_CANONICAL_MAHIMAHI_PREPARATION = (
    'playbooks/infrastructure/qemu_prepare_replay_source.yml',
    '808504107d55054f4942d2142493279db7dd65ab03b24fac0ecae0937520862b',
)


def _canonical_source_closure(config, playbooks, variables):
    """Resolve supported static Ansible sources or reject an incomplete closure."""
    root = Path(config["base"])
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("Canonical base source root must be canonical and nonsymlink")
    files, roles, visited, active = set(), [], set(), set()

    def no_local_plugins(directory):
        for source in directory.iterdir():
            if source.name in {"library", "module_utils"} or source.name.endswith("_plugins"):
                raise ValueError(f"Unsupported local base plugin source: {source}")
        collections = directory / "collections"
        content = collections / "ansible_collections"
        if collections.is_symlink() or content.exists() or content.is_symlink():
            raise ValueError(f"Unsupported local base collection source: {collections}")

    no_local_plugins(root)

    def contained(path):
        path = Path(path)
        if ".." in path.parts or not path.is_relative_to(root):
            raise ValueError(f"Base source escapes its repository: {path}")
        if any(item.is_symlink() for item in (path, *path.parents) if item.is_relative_to(root)):
            raise ValueError(f"Base source is a symlink: {path}")
        if not path.is_file():
            raise ValueError(f"Missing regular base source: {path}")
        files.add(str(path))
        return path

    def literal(value, parent, label):
        if not isinstance(value, str) or not value or "{{" in value or "{%" in value:
            raise ValueError(f"Base source requires a literal {label}: {value!r}")
        path = Path(value)
        if path.is_absolute():
            raise ValueError(f"Base source requires a repository-relative {label}: {value}")
        return contained(parent / path)

    def no_lookups(value):
        if isinstance(value, str) and re.search(r"\b(?:lookup|query|q)\s*\(", value):
            raise ValueError("Base source uses an unsupported controller lookup")
        if isinstance(value, dict):
            for child in value.values():
                no_lookups(child)
        elif isinstance(value, list):
            for child in value:
                no_lookups(child)

    def main_source(directory, section):
        candidate = directory / section / "main.yml"
        alternate = candidate.with_suffix(".yaml")
        if (not candidate.exists() and not alternate.exists()
            and any(path.exists() for path in (candidate.with_suffix(".json"),
                                              candidate.with_suffix("")))):
            raise ValueError("Unsupported base role entrypoint format")
        return alternate if not candidate.exists() and alternate.exists() else candidate

    artifact_keys = {"rm_containerd_setup_config_src", "rm_k8s_binary_override_tarball_path",
                     "rm_kubecontrol_node_archive_sha256"}

    def source_variables(value, *, artifact_inputs=False):
        if not isinstance(value, dict):
            raise ValueError("Base source variables must be a mapping")
        if any(not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", key)
               for key in value):
            raise ValueError("Base source variable names must be literal identifiers")
        validate_base_recipe_variables(value)
        if any(key.startswith("continuum_guest_python_")
               or key == "continuum_install_binary_override" for key in value):
            raise ValueError("Base source supplied reserved core Python or binary intent variables")
        if not artifact_inputs and artifact_keys.intersection(value):
            raise ValueError("Base artifact inputs require recipe or literal role parameters")

    def source_scope(value):
        if any(key in value for key in ("connection", "remote_user", "port", "delegate_to",
                                        "delegate_facts", "module_defaults", "vars_prompt",
                                        "collections")):
            raise ValueError("Base source supplied a reserved core transport or scope directive")
        if "vars" in value:
            role_include = any(key.removeprefix("ansible.builtin.") in {"include_role", "import_role"}
                               for key in value)
            source_variables(value["vars"], artifact_inputs=role_include)
        if "register" in value:
            source_variables({value["register"]: None})

    def role(entry, inherited):
        if isinstance(entry, str):
            name, overrides = entry, {}
        elif isinstance(entry, dict) and set(entry) <= {"role", "name", "vars", "when", "tags"}:
            name, overrides = entry.get("role", entry.get("name")), entry.get("vars", {})
        else:
            raise ValueError("Unsupported base role parameters")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            raise ValueError("Base source requires a literal contained role name")
        condition = entry.get("when") if isinstance(entry, dict) else None
        if (name == "mahimahi" and not variables.get(
            'continuum_enable_mahimahi', _mahimahi_enabled(config))
            and condition == "continuum_enable_mahimahi | default(false)"):
            return
        binary_guard = ('(continuum_install_binary_override | default(false)) '
                        'or ("kubecontrol" in inventory_hostname) '
                        'or ("kube_kata" in inventory_hostname)')
        if (name == "k8s_binary_override"
            and not variables.get("continuum_install_binary_override", False)
            and condition == [binary_guard]):
            # The scoped alias is vm_1, so the legacy hostname clauses are false.
            return
        BaseRecipe((), overrides)
        source_variables(overrides, artifact_inputs=True)
        effective = {**inherited, **overrides}
        key = ("role", name, canonical_json(effective))
        if key in active:
            raise ValueError("Cyclic base role dependency")
        if key in visited:
            return
        role_dir = _role_path(config, name)
        if role_dir is None:
            raise ValueError(f"Missing base role: {name}")
        role_dir = Path(role_dir)
        no_local_plugins(role_dir)
        if name == 'mahimahi':
            expected = root/'roles/infrastructure/mahimahi'
            if (role_dir != expected or inherited or entry != {
                'role': 'mahimahi', 'when': 'continuum_enable_mahimahi | default(false)',
            }):
                raise ValueError('Canonical Mahimahi requires its exact core inclusion')
            entries = list(role_dir.rglob('*'))
            if any(source.is_symlink() for source in entries):
                raise ValueError('Canonical Mahimahi source is a symlink')
            sources = [source for source in entries if not source.is_dir()]
            if {str(source.relative_to(role_dir)) for source in sources} != set(
                _CANONICAL_MAHIMAHI_FILES
            ):
                raise ValueError('Canonical Mahimahi source inventory differs')
            for source in sources:
                admitted = contained(source)
                if _file_digest(admitted) != _CANONICAL_MAHIMAHI_FILES[
                    str(source.relative_to(role_dir))
                ]:
                    raise ValueError('Canonical Mahimahi source differs from reviewed bytes')
            preparation = contained(root/_CANONICAL_MAHIMAHI_PREPARATION[0])
            if _file_digest(preparation) != _CANONICAL_MAHIMAHI_PREPARATION[1]:
                raise ValueError('Canonical Mahimahi preparation differs from reviewed bytes')
            roles.append((name, str(role_dir), {}))
            visited.add(key)
            return
        active.add(key)
        for source in role_dir.rglob("*"):
            if source.is_symlink() or not source.is_dir() and not source.is_file():
                raise ValueError(f"Invalid base role source: {source}")
            if source.is_file():
                contained(source)
                if source.suffix in {".yml", ".yaml"}:
                    no_lookups(_recipe_yaml(source))
                    if source.parent.name in {"defaults", "vars"}:
                        source_variables(_recipe_yaml(source) or {},
                                         artifact_inputs=source.parent.name == "defaults")
        _validate_base_role_sources(str(role_dir))
        roles.append((name, str(role_dir), effective))
        meta = main_source(role_dir, "meta")
        if meta.exists():
            data = _recipe_yaml(contained(meta)) or {}
            if not isinstance(data, dict) or not isinstance(data.get("dependencies", []), list):
                raise ValueError("Invalid base role metadata dependencies")
            if "collections" in data:
                raise ValueError("Unsupported base role collection directive")
            for dependency in data.get("dependencies", []):
                role(dependency, effective)
        tasks(main_source(role_dir, "tasks"), role_dir, name, effective)
        handlers = main_source(role_dir, "handlers")
        if handlers.exists():
            tasks(handlers, role_dir, name, effective)
        active.remove(key)
        visited.add(key)

    def local_input(module, value, role_dir, role_name, parent):
        if module == "script":
            command = value.get("cmd") if isinstance(value, dict) else value
            if not isinstance(command, str) or not command.split():
                raise ValueError("Unsupported local base script input")
            source = command.split()[0]
        elif isinstance(value, dict):
            if (module in {"copy", "unarchive"} and value.get("remote_src") is True
                or module == "copy" and "content" in value):
                return
            source = value.get("src")
        else:
            raise ValueError(f"Unsupported local base {module} input")
        if not isinstance(source, str):
            raise ValueError("Base local input path must be a string")
        # Existing explicit copied-input resolution handles these admitted artifact paths.
        known = {("containerd_setup", "{{ rm_containerd_setup_config_src }}"),
                 ("k8s_binary_override", "{{ rm_k8s_binary_override_tarball_path }}"),
                 ("kubecontrol_node", "{{ rm_k8s_binary_override_tarball_path }}")}
        if module == "copy" and (role_name, source) in known:
            return
        directory = role_dir / ("templates" if module == "template" else "files") if role_dir else parent
        path = literal(source, directory, "local input")
        if module == "template":
            syntax = {"block_start_string", "block_end_string", "variable_start_string",
                      "variable_end_string", "comment_start_string", "comment_end_string"}
            if syntax.intersection(value) or "remote_src" in value:
                raise ValueError("Unsupported base template syntax or source override")
            contents = path.read_text(encoding="utf-8")
            no_lookups(contents)
            if (re.search(r"{%[+-]?\s*(?:include|import|from|extends)\b", contents)
                or re.search(r"(?m)^\ufeff?#jinja2\s*:", contents)):
                raise ValueError("Unsupported base template dependency or syntax header")

    def tasks(path, role_dir=None, role_name=None, overrides=None):
        path = contained(path)
        no_local_plugins(path.parent)
        key = ("tasks", str(path), canonical_json(overrides or {}))
        if key in active:
            raise ValueError("Cyclic base task include")
        if key in visited:
            return
        active.add(key)
        document = _recipe_yaml(path)
        if not isinstance(document, list):
            raise ValueError(f"Invalid base task list: {path}")
        walk_tasks(document, path.parent, role_dir, role_name, overrides or {})
        active.remove(key)
        visited.add(key)

    def walk_tasks(document, parent, role_dir, role_name, overrides):
        # Short names are limited to the retained base footprint and supported source forms.
        # Qualified names use the same finite set: builtin routing can redirect other
        # ansible.builtin identifiers to unaccounted external collections.
        short_actions = {
            "apt", "apt_key", "apt_repository", "command", "copy", "dpkg_selections", "fail",
            "file", "get_url", "git", "lineinfile", "package_facts", "replace", "set_fact",
            "stat", "systemd", "tempfile", "unarchive", "user", "debug", "assert", "include_tasks",
            "import_tasks", "include_role", "import_role", "include_vars", "template", "script",
        }
        external_actions = {"ansible.posix.sysctl", "community.general.modprobe",
                            "community.general.alternatives"}
        qualified_actions = {"ansible.builtin." + name for name in short_actions | {"package"}}
        keywords = {
            "name", "when", "tags", "vars", "register", "changed_when", "failed_when", "args",
            "become", "become_user", "become_method", "environment", "notify", "listen", "loop",
            "loop_control", "retries", "delay", "until", "run_once", "check_mode", "diff",
            "ignore_errors", "ignore_unreachable", "no_log", "any_errors_fatal", "throttle",
            "timeout",
        }
        loops = {"with_items", "with_list", "with_dict", "with_nested", "with_together",
                 "with_sequence", "with_subelements", "with_flattened"}
        for task in document:
            if not isinstance(task, dict):
                raise ValueError("Invalid base task")
            no_lookups(task)
            source_scope(task)
            if any(key in task for key in ("include", "action", "local_action", "with_fileglob", "with_filetree")):
                raise ValueError("Unsupported dynamic base task source")
            for key, value in task.items():
                if not isinstance(key, str) or "{{" in key or "{%" in key:
                    raise ValueError("Base task action names must be literal")
                if key in keywords or key in loops:
                    continue
                module = key.removeprefix("ansible.builtin.")
                if module in {"include", "import_playbook", "add_host", "group_by"}:
                    raise ValueError("Unsupported base source or inventory mutation action")
                source_modules = {"include_tasks", "import_tasks", "include_role", "import_role",
                                  "include_vars", "copy", "template", "unarchive", "script"}
                if (key.rsplit(".", 1)[-1] in source_modules and module not in source_modules
                    or key.startswith("with_") and key not in loops):
                    raise ValueError("Unsupported dynamic base source action or lookup")
                if key not in short_actions | qualified_actions | external_actions | {
                    "block", "rescue", "always",
                }:
                    raise ValueError(f"Unsupported base task action: {key}")
                if module in source_modules and "args" in task:
                    raise ValueError("Unsupported separate base source action arguments")
                if module in {"include_tasks", "import_tasks"}:
                    if isinstance(value, dict) and set(value) != {"file"}:
                        raise ValueError("Unsupported base task include parameters")
                    source = value.get("file") if isinstance(value, dict) else value
                    tasks(literal(source, parent, "task include"), role_dir, role_name, overrides)
                elif module in {"include_role", "import_role"}:
                    if isinstance(value, str):
                        entry = {"name": value, "vars": task.get("vars", {})}
                    elif isinstance(value, dict) and set(value) == {"name"}:
                        entry = {**value, "vars": task.get("vars", {})}
                    else:
                        raise ValueError("Unsupported base role include")
                    role(entry, overrides)
                elif module == "include_vars":
                    if isinstance(value, dict) and set(value) != {"file"}:
                        raise ValueError("Unsupported base vars include parameters")
                    source = value.get("file") if isinstance(value, dict) else value
                    source = literal(source, role_dir / "vars" if role_dir else parent, "vars include")
                    value = _recipe_yaml(source)
                    no_lookups(value)
                    source_variables(value or {})
                elif module in {"copy", "template", "unarchive", "script"}:
                    local_input(module, value, role_dir, role_name, parent)
                elif module == "set_fact":
                    source_variables(value)
                elif module in {"assemble", "synchronize", "patch"} or key.startswith("with_file"):
                    raise ValueError("Unsupported local base source module")
                elif key in {"block", "rescue", "always"}:
                    if not isinstance(value, list):
                        raise ValueError("Invalid nested base task block")
                    walk_tasks(value, parent, role_dir, role_name, overrides)

    def playbook(path):
        path = contained(path)
        no_local_plugins(path.parent)
        key = ("playbook", str(path))
        if key in active:
            raise ValueError("Cyclic base playbook import")
        if key in visited:
            return
        active.add(key)
        document = _recipe_yaml(path)
        if not isinstance(document, list) or not document:
            raise ValueError("Invalid base playbook")
        for play in document:
            if not isinstance(play, dict):
                raise ValueError("Invalid base play")
            no_lookups(play)
            source_scope(play)
            if any(key.rsplit(".", 1)[-1] == "import_playbook"
                   and key not in {"import_playbook", "ansible.builtin.import_playbook"}
                   for key in play):
                raise ValueError("Unsupported base playbook import action")
            if "import_playbook" in play or "ansible.builtin.import_playbook" in play:
                source = play.get("import_playbook", play.get("ansible.builtin.import_playbook"))
                playbook(literal(source, path.parent, "playbook import"))
                continue
            sources = play.get("vars_files", [])
            if not isinstance(sources, list):
                raise ValueError("Unsupported base vars_files")
            for source in sources:
                value = _recipe_yaml(literal(source, path.parent, "vars file"))
                no_lookups(value)
                source_variables(value or {})
            entries = play.get("roles", [])
            if not isinstance(entries, list):
                raise ValueError("Base roles must be a literal list")
            for entry in entries:
                role(entry, {})
            for section in ("pre_tasks", "tasks", "post_tasks", "handlers"):
                walk_tasks(play.get(section, []), path.parent, None, None, {})
        active.remove(key)
        visited.add(key)

    no_lookups(variables)
    for play in playbooks:
        playbook(literal(play, root, "playbook"))
    return roles, sorted(files)


def _base_recipe_roles(config, playbooks, raw_base_name, *, variables=None, source_files=None):
    """Resolve the current recipes' literal role closure, not general Ansible logic."""
    if variables is not None:
        roles, files = _canonical_source_closure(config, playbooks, variables)
        if source_files is not None:
            source_files.extend(files)
        return roles
    pending = [(name, {}) for playbook in playbooks
               for name in _playbook_role_names(config, playbook)]
    roles = []
    visited = set()
    while pending:
        name, overrides = pending.pop(0)
        if name in visited:
            continue
        visited.add(name)
        if name == "mahimahi" and not _mahimahi_enabled(config):
            continue
        # This is the explicit hostname condition in k8s_base_install.yml.
        if name == "k8s_binary_override" and not any(
            token in raw_base_name for token in ("kubecontrol", "kube_kata")
        ):
            continue
        path = _role_path(config, name)
        if not path:
            raise RuntimeError("Cannot resolve required QEMU base role: %s" % name)
        _validate_base_role_sources(path)
        roles.append((name, path, overrides))
        for task_path in _files_under(os.path.join(path, "tasks")):
            if task_path.endswith((".yml", ".yaml")):
                pending.extend(_literal_role_includes(_recipe_yaml(task_path)))
    return roles


def _resolved_recipe_value(value, context, label):
    """Render only a known copied-source/version field with inventory input values."""
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("QEMU base recipe lacks %s" % label)
    try:
        return Environment(undefined=StrictUndefined).from_string(value).render(context).strip()
    except TemplateError as exc:
        raise RuntimeError("Cannot resolve QEMU base recipe %s: %s" % (label, exc)) from exc


def _node_archive_source(variables, overrides):
    """Use only the literal path and pin admitted by the Kubernetes software module."""
    path_key = "rm_k8s_binary_override_tarball_path"
    pin_key = "rm_kubecontrol_node_archive_sha256"
    path = variables.get(path_key)
    digest = variables.get(pin_key)
    if (not isinstance(path, str) or overrides.get(path_key, path) != path
        or any(token in path for token in ("{{", "{%", "{#"))):
        raise ValueError("Kubernetes node archive requires the admitted literal path")
    if (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
        or overrides.get(pin_key, digest) != digest):
        raise ValueError("Kubernetes node archive requires its admitted pin")
    return path


def _copied_base_recipe_inputs(config, roles, variables=None):
    """Return required copied files and values actually consumed by these roles."""
    canonical = variables is not None
    copied = []
    inputs = {}
    relevant = {name for name, _path, _overrides in roles}
    if not relevant.intersection({"containerd_setup", "docker_setup", "k8s_binary_override",
                                  "kubecontrol_node", "kubeedge_prereqs"}):
        return copied, inputs
    context = {
        "continuum_repo_root": os.path.abspath(config.get("base", ".")),
        "continuum_resource_manager_type": config_access.orchestrator_name(config),
    }
    if variables is None:
        version = config_access.orchestrator_overrides(config, ["kube_version"]).get(
            "kube_version", "v1.27.0"
        )
        context.update({
            "kubeversionstrp": version.replace(".", ""),
            "continuum_kubeversionstrp": version.replace(".", ""),
            "kubeversion_major": version[:-2],
            "continuum_kubeversion_major": version[:-2],
        })
    variables = variables or {}
    context.update(variables)
    if relevant.intersection({"containerd_setup", "docker_setup"}):
        inputs["registry"] = variables.get(
            "registry_ip", variables.get("continuum_registry_ip", config.get("registry", "")),
        )
    for name, path, overrides in roles:
        key = {"containerd_setup": "rm_containerd_setup_config_src",
               "k8s_binary_override": "rm_k8s_binary_override_tarball_path",
               "kubecontrol_node": "rm_k8s_binary_override_tarball_path",
               "kubeedge_prereqs": "rm_kubeedge_prereqs_repo_major_minor"}.get(name)
        if key is None:
            continue
        defaults_path = os.path.join(path, "defaults", "main.yml")
        defaults = _recipe_yaml(defaults_path) or {}
        if (name in {"k8s_binary_override", "kubecontrol_node"} and canonical
            and key not in variables and key not in overrides):
            raise RuntimeError(f"Canonical base requires explicit admitted {key}")
        node_archive = canonical and name == "kubecontrol_node"
        if node_archive:
            resolved = _node_archive_source(variables, overrides)
        else:
            value = overrides.get(key, variables.get(key, defaults.get(key)))
            resolved = _resolved_recipe_value(value, {**context, **overrides}, key)
        if name == "kubeedge_prereqs":
            inputs["kubeedge_repo_major_minor"] = resolved
            continue
        source = _repo_path(config, resolved)
        if canonical and name == "containerd_setup":
            root, candidate = Path(config["base"]), Path(source)
            if (".." in candidate.parts or not candidate.is_relative_to(root)
                or any(item.is_symlink() for item in (candidate, *candidate.parents)
                       if item.is_relative_to(root))):
                raise ValueError("Canonical containerd config must be contained and nonsymlink")
        try:
            if not os.path.isfile(source):
                raise OSError("not a regular file")
            if node_archive and (str(Path(source).resolve(strict=True)) != resolved
                                 or os.stat(source).st_nlink != 1):
                raise ValueError("Kubernetes node archive path must be canonical and single-link")
            # Validate readability now, before ANY owner-cache operation.
            with open(source, "rb") as filep:
                filep.read(1)
        except OSError as exc:
            raise RuntimeError(
                "Cannot read required QEMU base input %s (%s): %s" % (source, key, exc)
            ) from exc
        copied.append(source)
    return copied, inputs


def _base_install_fingerprints(config, playbooks, additional_files=(), roles=()):
    """Return content fingerprints for base-install playbooks and active role closure."""
    paths = set(additional_files)
    for playbook in playbooks:
        playbook_path = _repo_path(config, playbook)
        if os.path.exists(playbook_path):
            paths.add(playbook_path)

    for _name, role_path, _overrides in roles:
        paths.update(_files_under(role_path))

    base = os.path.abspath(config.get("base", "."))
    fingerprints = []
    for path in sorted(paths):
        relpath = os.path.relpath(path, base)
        fingerprints.append({"path": relpath, "sha256": _file_digest(path)})
    return fingerprints


def _mahimahi_enabled(config):
    """Return the same optional common-install intent used by the base build."""
    preset = config["infrastructure"].get("wireless_network_preset", "")
    return isinstance(preset, str) and preset.endswith("_mahimahi")


def _controller_timezone():
    """Read the exact controller timezone before any cache invalidation."""
    try:
        target = os.readlink("/etc/localtime")
    except OSError as exc:
        raise RuntimeError("Cannot read controller timezone /etc/localtime: %s" % exc) from exc
    if not isinstance(target, str) or not target.strip():
        raise RuntimeError("Controller timezone /etc/localtime has an empty symlink target")
    return target


@dataclass(frozen=True)
class BaseRecipe:
    """Ordered playbooks and effective scalar variables for one scoped base slot."""

    playbooks: tuple[str, ...]
    variables: Mapping[str, str | bool | int | float]

    def __post_init__(self):
        if (
            not isinstance(self.playbooks, tuple)
            or any(not isinstance(path, str) or not path for path in self.playbooks)
            or len(set(self.playbooks)) != len(self.playbooks)
        ):
            raise ValueError("QEMU base recipe playbooks must be an ordered unique tuple")
        if not isinstance(self.variables, Mapping) or any(
            not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", key)
            or not isinstance(value, (str, bool, int, float))
            or (isinstance(value, float) and not math.isfinite(value))
            for key, value in self.variables.items()
        ):
            raise ValueError("QEMU base recipe variables must be named finite scalars")
        object.__setattr__(self, "variables", MappingProxyType(dict(self.variables)))


def validate_base_recipe_variables(variables):
    """Keep transport, scope, login and interpreter authority in the core."""
    reserved = {
        "username", "base_path", "registry", "continuum_base_path", "continuum_home",
        "continuum_repo_root", "continuum_resource_manager_type", "continuum_username",
        "continuum_common_base_hosts", "continuum_enable_mahimahi", "continuum_base_images_by_host",
        "inventory_hostname", "inventory_hostname_short", "inventory_file", "inventory_dir",
        "groups", "group_names", "hostvars", "playbook_dir", "role_path", "role_name", "omit",
    }
    from modules.infrastructure.qemu.python_bootstrap import cache_identity
    identity = cache_identity(variables.get("continuum_guest_python_guest_release", "20.04"))
    if any(key in reserved or key.startswith(("ansible_", "mahimahi_", "continuum_replay_")) or (
        key.startswith("continuum_guest_python_") and key not in identity
    ) for key in variables):
        raise ValueError("Base recipe supplied a reserved core variable")
    if ("continuum_install_binary_override" in variables
        and type(variables["continuum_install_binary_override"]) is not bool):
        raise ValueError("Base binary override intent must be an explicit boolean")
    for key in ("registry_ip", "continuum_registry_ip"):
        if key in variables and (not isinstance(variables[key], str) or (
            variables[key] and not re.fullmatch(r"[A-Za-z0-9_.:-]+", variables[key])
        )):
            raise ValueError(f"Base recipe {key} must be a registry host and optional port")
    if ("registry_ip" in variables and "continuum_registry_ip" in variables
        and variables["registry_ip"] != variables["continuum_registry_ip"]):
        raise ValueError("Base recipe registry variables disagree")


def validate_base_recipe_sources(config, recipe):
    """Admit complete static sources and required copied inputs before effects."""
    validate_base_recipe_variables(recipe.variables)
    source_files = []
    roles = _base_recipe_roles(config, recipe.playbooks, "", variables=recipe.variables,
                               source_files=source_files)
    _copied_base_recipe_inputs(config, roles, recipe.variables)
    return source_files


def _canonical_base_recipe(config, raw_base_name):
    if "qemu_base_recipes" not in config:
        return None
    recipe = config["qemu_base_recipes"].get(raw_base_name)
    if not isinstance(recipe, BaseRecipe):
        raise ValueError(f"Missing canonical QEMU base recipe for {raw_base_name}")
    return recipe


def _base_cache_variables(config, variables, fingerprints):
    """Project only the reviewed controller repository locator out of cache identity."""
    if (variables.get("continuum_repo_root") != config["base"]
        or any(isinstance(value, str) and any(token in value for token in ("{{", "{%", "{#"))
               for value in variables.values())):
        return variables
    source_digest = hashlib.sha256(canonical_json(fingerprints)).hexdigest()
    if source_digest not in _RELOCATABLE_BASE_SOURCES:
        return variables
    return {**variables, "continuum_repo_root": "."}


def _expected_base_image_metadata(config, machines, raw_base_name, timezone=None):
    """Return the expected ready-marker payload for one base image."""
    recipe = _canonical_base_recipe(config, raw_base_name)
    if recipe is None:
        normalized_name = orchestration_schema.normalized_base_name(raw_base_name)
        playbooks = _base_install_playbooks_for_base_names(config, machines, [normalized_name])
        variables = None
    else:
        playbooks = list(recipe.playbooks)
        variables = dict(recipe.variables)
    recipe_inputs = {
        "timezone": _controller_timezone() if timezone is None else timezone,
        "mahimahi_enabled": (variables.get('continuum_enable_mahimahi', False)
                             if variables is not None else _mahimahi_enabled(config)),
    }
    image = guest_image(config["infrastructure"].get("guest_release", "20.04"))
    if image.release != "20.04":
        recipe_inputs["guest_image"] = image.identity()
    seed_policy = ("pinned_guest_seed_policy" if config.get("ssh_pinned_host_keys")
                   else "legacy_guest_seed_policy")
    recipe_inputs[seed_policy] = 3
    source_files = []
    if recipe_inputs["mahimahi_enabled"]:
        source = os.path.join(
            config["infrastructure"]["base_path"], ".continuum", "mahimahi", "repo"
        )
        recipe_inputs["mahimahi_source"] = "available" if os.path.isdir(source) else "pending-fetch"
        source_files = _files_under(source, exclude_git=True)
    fingerprint_playbooks = list(playbooks)
    if "playbooks/infrastructure/common_base_install.yml" not in fingerprint_playbooks:
        fingerprint_playbooks.append("playbooks/infrastructure/common_base_install.yml")
    roles = _base_recipe_roles(config, fingerprint_playbooks, raw_base_name,
                               variables=variables, source_files=source_files)
    if variables is None:
        copied_files, copied_inputs = _copied_base_recipe_inputs(config, roles)
    else:
        copied_files, copied_inputs = _copied_base_recipe_inputs(config, roles, variables)
    source_files.extend(copied_files)
    recipe_inputs.update(copied_inputs)
    recipe_inputs["preloaded_images"] = []
    if recipe is None:
        from infrastructure import image_registry  # pylint: disable=import-outside-toplevel
        recipe_inputs["preloaded_images"] = image_registry.qemu_base_preload_identities(
            config, machines, raw_base_name,
        )
    fingerprints = _base_install_fingerprints(
        config, fingerprint_playbooks, additional_files=source_files, roles=roles)
    if variables is not None:
        if any(name == "kubecontrol_node" for name, _, _ in roles):
            archive = variables["rm_k8s_binary_override_tarball_path"]
            pin = {"path": os.path.relpath(archive, config["base"]),
                   "sha256": variables["rm_kubecontrol_node_archive_sha256"]}
            if pin not in fingerprints:
                raise ValueError("Kubernetes node archive differs from the admitted pin")
        recipe_inputs["canonical_variables"] = _base_cache_variables(config, variables, fingerprints)
    return {
        "schema_version": 1,
        "status": "ready",
        "guest_user": orchestration_schema.guest_login_name(raw_base_name),
        "base_install_playbooks": playbooks,
        "base_install_fingerprints": fingerprints,
        "base_recipe_inputs": recipe_inputs,
    }


def _base_image_cache_invalid_reason(config, machines, raw_base_name, machine=None, expected=None):
    """Return an owner-proven cache validation reason, or None when valid."""
    if expected is None:
        expected = _expected_base_image_metadata(config, machines, raw_base_name)
    if machine is None:
        machine = m.Machine("localhost", True)
    paths = _base_image_paths(config, raw_base_name)
    response = _host_cache_operation(
        machine,
        config,
        "check",
        [paths["image"], paths["metadata"]],
        (
            {"protocol", "status", "reason"},
            {"protocol", "status", "metadata_b64"},
        ),
    )
    if response["status"] == "invalid":
        reason = response["reason"]
        if reason not in (
            "image missing",
            "metadata missing",
        ):
            raise RuntimeError("QEMU cache check returned an unknown invalid reason")
        return reason
    if response["status"] != "ok" or not isinstance(response.get("metadata_b64"), str):
        raise RuntimeError("QEMU cache check returned an invalid status")

    try:
        metadata_bytes = base64.b64decode(response["metadata_b64"], validate=True)
        payload = json.loads(metadata_bytes.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return "metadata malformed"
    if not isinstance(payload, dict):
        return "metadata invalid"

    schema_version = payload.get("schema_version")
    if (
        type(schema_version) is not int  # pylint: disable=unidiomatic-typecheck
        or schema_version != expected["schema_version"]
    ):
        return "metadata schema_version mismatch"
    inputs = expected.get("base_recipe_inputs", {})
    variables = inputs.get("canonical_variables", {})
    if variables.get("continuum_repo_root") == ".":
        # Old ready markers are valid at their original locator with all old fields intact.
        recipe = _canonical_base_recipe(config, raw_base_name)
        if recipe is not None and recipe.variables.get("continuum_repo_root") == config["base"]:
            original = {**variables, "continuum_repo_root": config["base"]}
            old_inputs = {**inputs, "canonical_variables": original}
            if payload == {**expected, "base_recipe_inputs": old_inputs}:
                return None
    for key, value in expected.items():
        if key == "schema_version":
            continue
        if payload.get(key) != value:
            return "metadata %s mismatch" % (key,)
    return None


def _canonical_base_image_metadata(config, machines, raw_base_name, timezone=None, *, expected=None):
    """Return deterministic canonical schema-v1 ready metadata bytes."""
    payload = expected
    if payload is None:
        payload = _expected_base_image_metadata(config, machines, raw_base_name, timezone=timezone)
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _write_base_image_metadata(
    config, machines, raw_base_name, machine=None, timezone=None, *, expected=None,
):
    """Atomically publish ready metadata on one owning physical host."""
    if machine is None:
        machine = m.Machine("localhost", True)
    encoded_payload = base64.b64encode(
        _canonical_base_image_metadata(
            config, machines, raw_base_name, timezone=timezone, expected=expected,
        )
    ).decode("ascii")
    response = _host_cache_operation(
        machine,
        config,
        "publish",
        [_base_image_metadata_path(config, raw_base_name), encoded_payload],
        ({"protocol", "status"},),
    )
    if response["status"] != "ok":
        raise RuntimeError("QEMU cache publication on %s did not succeed" % (machine.name,))


def _base_profile_token(config):
    """Return a deterministic feature-profile token for base image identity.

    The token encodes software/features baked into base images so cache reuse
    is safe across runs with different feature toggles.

    Args:
        config (dict): Parsed Continuum configuration.

    Returns:
        str: Stable token that identifies base-image feature selection.
    """
    wireless_preset = config["infrastructure"].get("wireless_network_preset", "")
    enable_mahimahi = isinstance(wireless_preset, str) and wireless_preset.endswith("_mahimahi")

    # Netperf is currently always installed in the QEMU base flow.
    return "np1_mm%s" % (int(enable_mahimahi))


def _system_virsh(config, owner, *args):
    """Run one checked command on the system libvirt connection of the owner."""
    operation = f"virsh {' '.join(args)} on {owner.name}"
    try:
        result = owner.process_on_owner(
            config, ["virsh", "--connect", "qemu:///system", *args], timeout_seconds=30,
        )
    except OSError as exc:
        raise RuntimeError(f"{operation} failed: {exc}") from exc
    return _single_process_result(result, operation)


def _domain_uuids(config, owner, *filters):
    lines = _system_virsh(config, owner, "list", "--all", *filters, "--uuid")
    uuids = [line.strip() for line in lines if line.strip()]
    if len(set(uuids)) != len(uuids) or any(
        not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", value)
        for value in uuids
    ):
        raise RuntimeError(f"Malformed system libvirt UUID inventory on {owner.name}")
    return uuids


def _domain_names(config, owner):
    return {
        line.strip()
        for line in _system_virsh(config, owner, "list", "--all", "--name")
        if line.strip()
    }


def _domain_xml(config, owner, uuid, *options):
    output = _system_virsh(config, owner, "dumpxml", *options, uuid)
    try:
        domain = ElementTree.fromstring("\n".join(output))
    except ElementTree.ParseError as exc:
        raise RuntimeError(f"Invalid libvirt XML for {uuid} on {owner.name}") from exc
    if domain.tag != "domain" or domain.findtext("uuid") != uuid or not domain.findtext("name"):
        raise RuntimeError(f"Cannot verify libvirt identity for {uuid} on {owner.name}")
    return domain


def _disk_paths(config, owner, domain, *, startup):
    paths = set()
    for source in domain.findall("./devices/disk//source"):
        paths.update(source.get(key) for key in ("file", "dev", "dir") if source.get(key))
        pool, volume = source.get("pool"), source.get("volume")
        if startup and (pool or volume):
            if not (pool and volume):
                raise RuntimeError(f"Incomplete libvirt volume source on {owner.name}")
            result = _system_virsh(config, owner, "vol-path", f"--pool={pool}", f"--vol={volume}")
            if len(result) != 1 or not os.path.isabs(result[0]):
                raise RuntimeError(f"Cannot resolve libvirt volume {pool}/{volume} on {owner.name}")
            paths.add(result[0])
    return paths


def _domain_file_disks(domain):
    disks = domain.findall("./devices/disk")
    if len(disks) != 2:
        return {}
    actual = {}
    for disk in disks:
        target = disk.find("target")
        source = disk.find("source")
        if disk.get("type") != "file" or target is None or source is None:
            return {}
        actual[target.get("dev")] = source.get("file")
    return actual


def _expected_disk_pair(name, root):
    return {
        "vda": os.path.join(root, f"{name}.qcow2"),
        "vdb": os.path.join(root, f"user_data_{name}.img"),
    }


def _owned_startup_workspaces(config, owner, workspaces):
    if not workspaces:
        return set()
    uid = _single_process_result(
        owner.process_on_owner(config, ["id", "-u"], timeout_seconds=30),
        f"Read physical login UID on {owner.name}",
    )
    # libvirt can change live disk ownership. Check the directory Continuum created instead.
    directories = sorted(workspaces)
    read_uids = (
        "command -v stat >/dev/null || exit 1; "
        "for path; do stat -c %u -- \"$path/.\" 2>/dev/null || printf '?\\n'; done"
    )
    uids = _single_process_result(
        owner.process_on_owner(
            config, ["sh", "-c", read_uids, "sh", *directories],
            timeout_seconds=30,
        ),
        f"Read Continuum workspace ownership on {owner.name}",
    )
    if (len(uid) != 1 or not uid[0].isdecimal() or len(uids) != len(directories)
            or not all(value == "?" or value.isdecimal() for value in uids)):
        raise RuntimeError(f"Cannot verify Continuum workspace ownership on {owner.name}")
    return {path for path, workspace_uid in zip(directories, uids) if workspace_uid == uid[0]}


def _cleanup_targets(config, owner, *, startup):
    """Read inventory and prove ownership before the caller mutates any host."""
    expected = set(
        owner.cloud_controller_names + owner.cloud_names + owner.edge_names
        + owner.endpoint_names + owner.base_names
    )
    # Domain names carry the controller username, which may differ from the worker login.
    suffix = r"[^/\s]+" if startup else re.escape(config["username"])
    names = re.compile(
        r"(?:cloud_controller|(?:cloud|edge|endpoint|base)[0-9]+"
        r"|base_(?:cloud|edge)_[a-zA-Z0-9_-]+_np1_mm[01]_[0-9]+"
        r"|base_endpoint_np1_mm[01]_[0-9]+)_" + suffix
    )
    uuids = _domain_uuids(config, owner)
    transient = set(_domain_uuids(config, owner, "--transient"))
    if not transient.issubset(uuids):
        raise RuntimeError(f"System libvirt inventory changed during cleanup on {owner.name}")

    base = config["infrastructure"]["base_path"]
    root = os.path.join(base, ".continuum/images")
    lexical_root = os.path.normpath(root)
    entries = []
    references = set()
    identities = [(uuid, None) for uuid in uuids]
    if not startup:
        identities = []
        for name in sorted(expected & _domain_names(config, owner)):
            if not names.fullmatch(name):
                raise RuntimeError(f"Unexpected saved QEMU domain name {name!r} on {owner.name}")
            result = _system_virsh(config, owner, "domuuid", name)
            matching = [line.strip() for line in result if line.strip()]
            if len(matching) != 1 or matching[0] not in uuids:
                raise RuntimeError(f"Cannot bind saved domain {name} to a UUID on {owner.name}")
            identities.append((matching[0], name))

    for uuid, expected_name in identities:
        active_xml = _domain_xml(config, owner, uuid)
        name = active_xml.findtext("name")
        if expected_name is not None and name != expected_name:
            raise RuntimeError(f"Saved domain {expected_name} changed identity on {owner.name}")
        sources = _disk_paths(config, owner, active_xml, startup=startup)
        if startup and uuid not in transient:
            inactive = _domain_xml(config, owner, uuid, "--inactive")
            sources.update(_disk_paths(config, owner, inactive, startup=True))
        references.update(sources)
        disks = _domain_file_disks(active_xml)
        old_root = ""
        if startup and uuid in transient and names.fullmatch(name) and disks.get("vda"):
            parent = os.path.dirname(disks["vda"])
            if (os.path.isabs(parent) and parent.endswith("/.continuum/images")
                    and disks == _expected_disk_pair(name, parent)):
                old_root = parent
                workspace = os.path.dirname(old_root)
                references.update((old_root, workspace, os.path.dirname(workspace)))
        entries.append((uuid, name, disks, sources, old_root))

    raw_paths = [base, root, *sorted(references)]
    resolved = _single_process_result(
        owner.process_on_owner(
            config, ["realpath", "-m", "--", *raw_paths], timeout_seconds=30,
        ),
        f"Resolve image and domain paths on {owner.name}",
    )
    if len(resolved) != len(raw_paths) or not all(os.path.isabs(path) for path in resolved):
        raise RuntimeError(f"Cannot verify canonical libvirt disk paths on {owner.name}")
    paths = dict(zip(raw_paths, resolved))
    canonical_root = paths[root]
    if canonical_root != os.path.join(paths[base], ".continuum/images"):
        raise RuntimeError(f"Image workspace resolves outside the configured base on {owner.name}")

    startup_workspaces = {}
    for uuid, name, disks, _, old_root in entries:
        if old_root:
            raw_workspace = os.path.dirname(old_root)
            workspace = paths[raw_workspace]
            if (workspace == os.path.join(paths[os.path.dirname(raw_workspace)], ".continuum")
                    and paths[old_root] == os.path.join(workspace, "images")
                    and {dev: paths.get(path) for dev, path in disks.items()}
                    == _expected_disk_pair(name, paths[old_root])):
                startup_workspaces[uuid] = workspace
    owned_workspaces = _owned_startup_workspaces(config, owner, set(startup_workspaces.values()))

    targets = []
    for uuid, name, disks, sources, _ in entries:
        owned = (
            startup_workspaces.get(uuid) in owned_workspaces if startup else
            uuid in transient and {dev: paths.get(path) for dev, path in disks.items()}
            == _expected_disk_pair(name, canonical_root)
        )
        if owned:
            targets.append((uuid, name))
            continue
        if name in expected or (startup and any(
            os.path.commonpath([canonical_root, paths[path]]) == canonical_root
            or (os.path.isabs(lexical_root) and os.path.isabs(path)
                and os.path.commonpath([lexical_root, path]) == lexical_root)
            for path in sources
        )):
            raise RuntimeError(
                f"Protected system libvirt domain {name} ({uuid}) on {owner.name} "
                f"conflicts with the planned workspace {canonical_root}"
            )
    return expected, targets, set(uuids)


def _cleanup_domains(config, machines, *, startup):
    inventories = [
        (owner, *_cleanup_targets(config, owner, startup=startup)) for owner in machines
    ]
    failures = []
    for owner, expected, targets, initial_uuids in inventories:
        for uuid, name in targets:
            try:
                _system_virsh(config, owner, "destroy", uuid)
            except RuntimeError as exc:
                failures.append(f"{name} ({uuid}) on {owner.name}: {exc}")

        try:
            remaining_uuids = set(_domain_uuids(config, owner))
            if startup and remaining_uuids - initial_uuids:
                failures.append(f"System libvirt inventory changed during startup on {owner.name}")
            remaining_names = _domain_names(config, owner)
            for uuid, name in targets:
                if uuid in remaining_uuids:
                    failures.append(f"{name} ({uuid}) still present on {owner.name}")
            conflicts = (expected | {name for _, name in targets}) & remaining_names
            if conflicts:
                failures.append(f"Domains still present on {owner.name}: {', '.join(sorted(conflicts))}")
        except RuntimeError as exc:
            failures.append(str(exc))
    if failures:
        raise RuntimeError("QEMU cleanup could not be verified:\n" + "\n".join(failures))


def cleanup_startup(config, machines):
    """Stop old Continuum guests owned by the physical login on each host."""
    _cleanup_domains(config, machines, startup=True)


def inspect_fresh_start(config, owner, *, required_vcpus):
    """Read the system inventory and refuse any account-wide reclaim in a pilot."""
    output = _system_virsh(config, owner, "domcapabilities", "--virttype", "kvm")
    try:
        capabilities = ElementTree.fromstring("\n".join(output))
        vcpus = int(capabilities.find("./vcpu").attrib["max"])
    except (ElementTree.ParseError, AttributeError, KeyError, ValueError) as exc:
        raise RuntimeError(f"Cannot verify KVM domain capabilities on {owner.name}") from exc
    if capabilities.findtext("domain") != "kvm" or vcpus < required_vcpus:
        raise RuntimeError(f"KVM on {owner.name} cannot host a {required_vcpus}-vCPU guest")
    _, targets, uuids = _cleanup_targets(config, owner, startup=True)
    if targets:
        names = ", ".join(f"{name} ({uuid})" for uuid, name in targets)
        raise RuntimeError(
            f"Unexpected same-account QEMU reclaim candidates on {owner.name}: {names}"
        )
    return frozenset(uuids)


@dataclass(frozen=True)
class BoundDomain:
    """Verified identity of one transient domain and its two runtime disks."""

    owner_id: str
    uuid: str
    name: str
    disks: tuple[str, str]


def _bound_domain(config, owner, uuid, name):
    root = os.path.join(config["infrastructure"]["base_path"], ".continuum", "images")
    disks = _expected_disk_pair(name, root)
    return BoundDomain(owner.name, uuid, name, (disks["vda"], disks["vdb"]))


def _owner_realpaths(config, owner, paths):
    """Resolve disk namespaces on their owning host, never on a different machine."""
    if owner.is_local:
        return tuple(os.path.realpath(path) for path in paths)
    paths = tuple(paths)
    if not paths:
        return ()
    if any(not isinstance(path, str) or not path.startswith('/') or '\0' in path
           for path in paths):
        raise RuntimeError(f'Invalid disk path on {owner.name}')
    output = _single_process_result(owner.process_on_owner(
        config, ['/usr/bin/realpath', '-m', '--', *paths], timeout_seconds=30),
        'owner disk resolution')
    if len(output) != len(paths) or any(not path.startswith('/') for path in output):
        raise RuntimeError(f'Invalid disk resolution on {owner.name}')
    return tuple(output)


def _unlink_owner_seed(config, owner, path):
    if owner.is_local:
        _unlink_seed(path)
    else:
        _single_process_result(owner.process_on_owner(
            config, ['rm', '-f', '--', path], timeout_seconds=30), 'owner seed removal')


def _inspect_local_domain(config, owner, uuid, transient):
    domain = _domain_xml(config, owner, uuid)
    name = domain.findtext("name")
    planned_names = (
        owner.cloud_controller_names + owner.cloud_names + owner.edge_names
        + owner.endpoint_names + owner.base_names
    )
    if name not in planned_names:
        return None
    bound = _bound_domain(config, owner, uuid, name)
    expected = dict(zip(("vda", "vdb"), bound.disks))
    actual = _domain_file_disks(domain)
    matching = actual == expected
    if not owner.is_local:
        admitted = config.get('qemu_owner_roots', {}).get(owner.name)
        if admitted is None:
            raise RuntimeError(f'Missing admitted owner root for {owner.name}')
        real_expected = _owner_realpaths(config, owner, bound.disks)
        required = tuple(os.path.join(admitted, '.continuum', 'images', os.path.basename(path))
                         for path in bound.disks)
        matching = (set(actual) == set(expected) and real_expected == required
                    and _owner_realpaths(config, owner, tuple(actual[key] for key in expected))
                    == real_expected)
    if (
        uuid not in transient
        or not matching
        or owner.is_local and any(os.path.realpath(path) != path for path in bound.disks)
    ):
        raise RuntimeError(f"Protected QEMU domain {name} ({uuid}) on {owner.name}")
    return bound


def bind_new_domains(config, owner, before):
    """Bind each new local domain independently and report any protected conflicts."""
    new = set(_domain_uuids(config, owner)) - before
    transient = set(_domain_uuids(config, owner, "--transient"))
    bound, problems = [], []
    for uuid in sorted(new):
        try:
            domain = _inspect_local_domain(config, owner, uuid, transient)
        except RuntimeError as exc:
            problems.append(str(exc))
            continue
        if domain is not None:
            bound.append(domain)
    return tuple(bound), tuple(problems)


def verify_bound_domains(config, owner, bound):
    """Verify the recorded local UUIDs and their exact running domain identities."""
    live = set(_domain_uuids(config, owner, "--state-running", "--transient"))
    for expected in bound:
        if expected.uuid not in live:
            raise RuntimeError(
                f"Expected running transient QEMU domain {expected.name} ({expected.uuid})"
            )
        if _inspect_local_domain(config, owner, expected.uuid, live) != expected:
            raise RuntimeError(
                f"Retained QEMU domain identity changed for {expected.name} ({expected.uuid})"
            )


def destroy_bound_domains(config, owner, bound):
    """Destroy only previously bound UUIDs which still have their exact ownership."""
    if not bound:
        return
    live = set(_domain_uuids(config, owner))
    transient = set(_domain_uuids(config, owner, "--transient"))
    failures = []
    for domain in bound:
        if domain.uuid not in live:
            continue
        try:
            current = _inspect_local_domain(config, owner, domain.uuid, transient)
            if domain != current:
                raise RuntimeError(
                    f"QEMU domain {domain.name} ({domain.uuid}) changed ownership on {owner.name}"
                )
            _system_virsh(config, owner, "destroy", domain.uuid)
        except RuntimeError as exc:
            failures.append(str(exc))
    remaining = set(_domain_uuids(config, owner))
    retained = sorted(remaining.intersection(domain.uuid for domain in bound))
    if retained:
        failures.append(f"Bound QEMU domains remain on {owner.name}: {', '.join(retained)}")
    if failures:
        raise RuntimeError("\n".join(failures))


def delete_vms(config, machines):
    """Tear down only the state-attributed transient domains of this deployment."""
    _cleanup_domains(config, machines, startup=False)


def add_options(_config):
    """Add config options for a particular module

    Args:
        config (ConfigParser): ConfigParser object

    Returns:
        list(list()): Options to add
    """
    # Future cleanup: move base_ip and related logic here; that path is not generic
    # because GCP does not use it.
    return []


def verify_options(parser, config):
    """Verify the config from the module's requirements

    Args:
        parser (ArgumentParser): Argparse object
        config (ConfigParser): ConfigParser object
    """
    if config["infrastructure"]["provider"] != "qemu":
        parser.error("ERROR: Infrastructure provider should be qemu")


@dataclass(frozen=True)
class Guest:
    """An assigned QEMU resource with its domain name and address."""

    placement: Placement
    name: str
    ip: str


_GUEST_BUCKETS = {
    "cloud_controller": "cloud_controller",
    "cloud": "clouds",
    "edge": "edges",
    "endpoint": "endpoints",
}


def _base_ip_names(config, machine_tiers):
    """Yield base image names and IPs in owner order for both QEMU entry points."""
    infra = config["infrastructure"]
    middle, postfix = infra["middleIP_base"], config["postfixIP_lower"]
    infra_only = config_access.infra_only(config)
    username = config["username"]
    if not infra_only:
        rm = config_access.orchestrator_name(config) or "none"
        rm = "kubeedge" if rm == "mist" else rm
        profile = _base_profile_token(config)

    for index, (machine, tiers) in enumerate(machine_tiers):
        if infra_only:
            names = [f"base{index}_{username}"]
        else:
            names = [
                f"base_{tier}_{rm}_{profile}_{index}_{username}"
                for tier in ("cloud", "edge") if tier in tiers
            ]
            if "endpoint" in tiers:
                names.append(f"base_endpoint_{profile}_{index}_{username}")
        for name in names:
            yield machine, name, f"{infra['prefixIP']}.{middle}.{postfix}"
            middle, postfix = network.next_configured_ip(config, middle, postfix)


def _validate_empty_guest_buckets(machine):
    for bucket, count in _GUEST_BUCKETS.items():
        if any(getattr(machine, field) for field in (
            count, f"{bucket}_names", f"{bucket}_ips", f"{bucket}_ips_internal",
        )):
            raise ValueError(f"QEMU owner {machine.name!r} has populated guest buckets")
    if machine.base_names or machine.base_ips:
        raise ValueError(f"QEMU owner {machine.name!r} has populated base buckets")


def _validate_identity(name, ip, names, addresses):
    if not re.fullmatch(r"[^/\s]+", name):
        raise ValueError(f"invalid QEMU domain name {name!r}")
    if name in names:
        raise ValueError(f"duplicate QEMU domain name {name!r}")
    try:
        IPv4Address(ip)
    except ValueError as exc:
        raise ValueError(f"invalid QEMU IPv4 address {ip!r}") from exc
    if ip in addresses:
        raise ValueError(f"duplicate QEMU IPv4 address {ip}")
    names.add(name)
    addresses.add(ip)


def set_placement_ip_names(config, machines, placements) -> tuple[Guest, ...]:
    """Assign canonical identities, then populate existing owner-local launch buckets.

    Pass the active owners in admission order. All addresses and identities are
    checked before owner metadata is changed.
    """
    placements = tuple(placements)
    infra = config["infrastructure"]
    generate.validate_placements(placements, cpu_pin=infra.get("cpu_pin"))
    owners = {}
    tiers = {}
    for machine in machines:
        if machine.name in owners:
            raise ValueError(f"duplicate QEMU owner {machine.name!r}")
        _validate_empty_guest_buckets(machine)
        owners[machine.name] = machine
        tiers[machine.name] = set()

    middle, postfix = infra["middleIP"], config["postfixIP_lower"]
    if not 1 <= postfix < config["postfixIP_upper"] <= 255:
        raise ValueError("invalid QEMU IPv4 postfix range")
    names, addresses, vm_ids = set(), set(), set()
    guests = []
    for placement in placements:
        resource = placement.resource
        owner = placement.owner_id
        if owner not in owners:
            raise ValueError(f"QEMU placement owner {owner!r} is not active")
        if resource.vm_id in vm_ids:
            raise ValueError(f"duplicate QEMU VM ID {resource.vm_id}")
        vm_ids.add(resource.vm_id)
        tier = resource.tier
        controller = resource.tags.get("role") == "controller"
        if tier not in ("cloud", "edge", "endpoint") or (controller and tier != "cloud"):
            raise ValueError(f"invalid QEMU tier or controller role for VM {resource.vm_id}")
        bucket = "cloud_controller" if controller else tier
        stem = bucket if controller else f"{tier}{resource.vm_id}"
        name = f"{stem}_{config['username']}"
        ip = f"{infra['prefixIP']}.{middle}.{postfix}"
        _validate_identity(name, ip, names, addresses)
        middle, postfix = network.next_configured_ip(config, middle, postfix)
        guests.append((Guest(placement, name, ip), owners[owner], bucket))
        tiers[owner].add(tier)

    if any(not host_tiers for host_tiers in tiers.values()):
        raise ValueError("QEMU guest identities require only active owners")
    bases = tuple(_base_ip_names(config, ((host, tiers[host.name]) for host in machines)))
    for _, name, ip in bases:
        _validate_identity(name, ip, names, addresses)

    for guest, machine, bucket in guests:
        count = _GUEST_BUCKETS[bucket]
        setattr(machine, count, getattr(machine, count) + 1)
        getattr(machine, f"{bucket}_names").append(guest.name)
        getattr(machine, f"{bucket}_ips").append(guest.ip)
        getattr(machine, f"{bucket}_ips_internal").append(guest.ip)
    for machine, name, ip in bases:
        machine.base_names.append(name)
        machine.base_ips.append(ip)
    return tuple(guest for guest, _, _ in guests)


def set_ip_names(config, machines, nodes_per_machine):
    """Set amount of cloud / edge / endpoints nodes per machine, and their IPs / hostnames.

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
        nodes_per_machine (list(set)): List of 'cloud', 'edge', 'endpoint' sets containing
            the number of those machines per physical node
    """
    logging.info("Set the IPs and names of all VMs for each physical machine")
    middle_ip = config["infrastructure"]["middleIP"]
    postfix_ip = config["postfixIP_lower"]

    cloud_index = 0
    edge_index = 0
    endpoint_index = 0
    for machine, nodes in zip(machines, nodes_per_machine):
        # Set IP / name for controller (on first machine only)
        if (
            machine == machines[0]
            and not config["mode"] == "endpoint"
            and config_access.orchestrator_name(config) != "mist"
            and nodes["cloud"] > 0
        ):
            machine.cloud_controller = int(nodes["cloud"] > 0)
            machine.clouds = nodes["cloud"] - int(nodes["cloud"] > 0)

            ip = "%s.%s.%s" % (config["infrastructure"]["prefixIP"], middle_ip, postfix_ip)
            machine.cloud_controller_ips.append(ip)
            machine.cloud_controller_ips_internal.append(ip)

            name = "cloud_controller_%s" % (config["username"])
            machine.cloud_controller_names.append(name)
            middle_ip, postfix_ip = network.next_configured_ip(config, middle_ip, postfix_ip)
        else:
            machine.cloud_controller = 0
            machine.clouds = nodes["cloud"]

        machine.edges = nodes["edge"]
        machine.endpoints = nodes["endpoint"]

        # Set IP / name for cloud
        for _ in range(machine.clouds):
            ip = "%s.%s.%s" % (config["infrastructure"]["prefixIP"], middle_ip, postfix_ip)
            machine.cloud_ips.append(ip)
            machine.cloud_ips_internal.append(ip)
            middle_ip, postfix_ip = network.next_configured_ip(config, middle_ip, postfix_ip)

            name = "cloud%i_%s" % (cloud_index, config["username"])
            machine.cloud_names.append(name)
            cloud_index += 1

        # Set IP / name for edge
        for _ in range(machine.edges):
            ip = "%s.%s.%s" % (config["infrastructure"]["prefixIP"], middle_ip, postfix_ip)
            machine.edge_ips.append(ip)
            machine.edge_ips_internal.append(ip)
            middle_ip, postfix_ip = network.next_configured_ip(config, middle_ip, postfix_ip)

            name = "edge%i_%s" % (edge_index, config["username"])
            machine.edge_names.append(name)
            edge_index += 1

        # Set IP / name for endpoint
        for _ in range(machine.endpoints):
            ip = "%s.%s.%s" % (config["infrastructure"]["prefixIP"], middle_ip, postfix_ip)
            machine.endpoint_ips.append(ip)
            machine.endpoint_ips_internal.append(ip)
            middle_ip, postfix_ip = network.next_configured_ip(config, middle_ip, postfix_ip)

            name = "endpoint%i_%s" % (endpoint_index, config["username"])
            machine.endpoint_names.append(name)
            endpoint_index += 1

    machine_tiers = (
        (machine, {
            tier for tier, count in (
                ("cloud", machine.cloud_controller + machine.clouds),
                ("edge", machine.edges),
                ("endpoint", machine.endpoints),
            ) if count
        })
        for machine, _ in zip(machines, nodes_per_machine)
    )
    for machine, name, ip in _base_ip_names(config, machine_tiers):
        machine.base_names.append(name)
        machine.base_ips.append(ip)


def copy(config, machines):
    """Copy generated QEMU XML and cloud-init files to each owning host."""
    logging.info("Start copying infrastructure files to all nodes")
    destination = os.path.join(config["infrastructure"]["base_path"], ".continuum/")
    tmp_dir = config.get("tmp_dir") or os.path.join(config["base"], ".tmp")
    for machine in machines:
        names = (
            machine.cloud_controller_names + machine.cloud_names + machine.edge_names
            + machine.endpoint_names + machine.base_names
        )
        sources = [
            os.path.join(tmp_dir, filename)
            for name in names
            for filename in (
                f"domain_{name}.xml", f"user_data_{name}.yml", f"network_config_{name}.yml",
            )
        ]
        if machine.is_local:
            results = machine.process(config, [["cp", "--", source, destination]
                                               for source in sources])
        else:
            results = [machine.copy_to_worker(config, sources, destination)]
        for output, error in results:
            if error or output:
                logging.error("QEMU file transfer to %s failed: %s", machine.name,
                              "\n".join(error + output))
                sys.exit(1)


def os_image(config, machines, runner=None):
    """Check if the os image with Ubuntu 20.04 already exists,
    and if not create the image (on all machines)

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
        runner (AnsibleRunner, optional): Shared runner instance for playbook execution.
    """
    logging.info("Check if a new OS image needs to be created")
    image = guest_image(config["infrastructure"].get("guest_release", "20.04"))
    if image.release != "20.04":
        _pinned_os_image(config, machines, image, runner)
        return
    need_image = False
    for machine in machines:
        image_path = os.path.join(
            config["infrastructure"]["base_path"], ".continuum/images/ubuntu2004.qcow2"
        )
        command = [
            "find",
            image_path,
        ]
        output, error = machine.process(config, command, ssh=machine.name)[0]

        if error or not output:
            need_image = True
            break
        if machine.is_local and not os.access(image_path, os.R_OK):
            logging.info("Cached OS image is unreadable; removing and rebuilding: %s", image_path)
            _delete_local_path(image_path)
            resize_marker = os.path.join(
                config["infrastructure"]["base_path"],
                ".continuum/images/.ubuntu2004.qcow2_resized",
            )
            _delete_local_path(resize_marker)
            need_image = True
            break

    if runner is None:
        runner = ansible.AnsibleRunner(config, machines)

    if need_image:
        logging.info("Need to install OS image")
        runner.run_playbook(
            "playbooks/infrastructure/qemu_prepare_os.yml",
            inventory="machine",
        )
    else:
        logging.info("OS image is already there")


def _pinned_os_image(config, machines, image, runner):
    """Prepare or verify one finite source without adopting incomplete converted bytes."""
    path = os.path.join(config["infrastructure"]["base_path"], ".continuum/images",
                        image.qcow2_name)
    marker = path + ".source.json"
    pending = []
    for machine in machines:
        result = _host_cache_operation(machine, config, "source-check", [path, marker], (
            {"protocol", "status"}, {"protocol", "status", "metadata_b64", "sha256"},
        ))
        if result["status"] == "absent":
            pending.append(machine)
            continue
        expected = {"kind": "ContinuumQemuOsImage", "schema_version": 1, "status": "ready",
                    "source": image.identity(), "qcow2_sha256": result["sha256"]}
        if (result["status"] != "ok" or base64.b64decode(result["metadata_b64"], validate=True)
            != canonical_json(expected) + b"\n"):
            raise ValueError("QEMU OS image source cache identity differs; preserve its evidence")
    if not pending:
        return
    # Existing entries must not be downloaded, relabeled or altered by this call.
    if len(pending) != len(machines):
        raise ValueError("QEMU pinned OS source preparation requires consistent fresh owner slots")
    if runner is None:
        runner = ansible.AnsibleRunner(config, machines)
    runner.run_playbook("playbooks/infrastructure/qemu_prepare_os.yml", inventory="machine",
                        extra_vars=image.role_variables())
    for machine in pending:
        actual = _host_cache_operation(machine, config, "fingerprint", [path], (
            {"protocol", "status", "sha256"},
        ))
        if actual["status"] != "ok" or not re.fullmatch(r"[0-9a-f]{64}", actual["sha256"]):
            raise ValueError("QEMU OS image fingerprint is invalid")
        payload = {"kind": "ContinuumQemuOsImage", "schema_version": 1, "status": "ready",
                   "source": image.identity(), "qcow2_sha256": actual["sha256"]}
        encoded = base64.b64encode(canonical_json(payload) + b"\n").decode("ascii")
        _host_cache_operation(machine, config, "publish", [marker, encoded], (
            {"protocol", "status"},
        ))


def validate_canonical_base_install(config, machines, base_installer):
    """Reject incomplete recipes or a missing scoped installer before host effects."""
    if "qemu_base_recipes" not in config:
        return
    names = [name for machine in machines for name in machine.base_names]
    recipes = config["qemu_base_recipes"]
    if not isinstance(recipes, Mapping) or len(set(names)) != len(names) or set(recipes) != set(names):
        raise ValueError("Canonical QEMU base recipes must cover the exact base slots")
    if config.get("prefetch_image_requirements") != []:
        raise ValueError("Canonical QEMU base preloads require a separate pinned-image contract")
    slots = [_canonical_base_recipe(config, name) for name in names]
    if not callable(base_installer) and (
        base_installer is not None or any(recipe.playbooks for recipe in slots)
    ):
        raise ValueError("Canonical QEMU base recipes require a scoped base installer")


def _install_canonical_base_recipes(config, selected_entries, base_installer, *,
                                    before=None, bound=()):
    pending = []
    for owner, name, _normalized, _reason in selected_entries:
        recipe = _canonical_base_recipe(config, name)
        if recipe.playbooks:
            pending.append((owner, name, recipe))

    def install(owner, name, recipe):
        if before is not None:
            _verify_base_bindings(config, owner, before, bound)
        ip = owner.base_ips[owner.base_names.index(name)]
        base_installer(owner, name, ip, recipe)

    if len(pending) <= 1:
        for entry in pending:
            install(*entry)
        return
    failures = []
    with ThreadPoolExecutor(max_workers=min(4, len(pending))) as executor:
        futures = [executor.submit(install, *entry) for entry in pending]
        for future in futures:
            try:
                future.result()
            except BaseException as error:
                failures.append(error)
    if failures:
        for error in failures[1:]:
            failures[0].add_note(f"Additional base installer failure: {error!r}")
        raise failures[0]


def _verify_canonical_base_snapshot(config, machines, entries, timezone, expected_by_slot):
    for _, name, _, _ in entries:
        observed = _expected_base_image_metadata(config, machines, name, timezone=timezone)
        if observed != expected_by_slot[name]:
            raise RuntimeError(f"QEMU base recipe changed during preparation of {name}")


def _wait_for_cloud_init(config, owner, name, ip, deadline):
    """Early networking can make SSH available before the guest finishes configuration."""
    remaining = deadline - time.monotonic()
    if remaining > 0:
        login = orchestration_schema.guest_login_name(name)
        [(output, errors)] = owner.process(
            config, ["cloud-init", "status", "--wait", "--format", "json"],
            ssh=f"{login}@{ip}", timeout_seconds=remaining,
        )
        if not errors:
            try:
                status = json.loads("\n".join(output))
            except json.JSONDecodeError:
                status = None
            if (isinstance(status, dict) and status.get("status") == "done"
                    and status.get("extended_status") == "done"):
                return
    raise RuntimeError(f"Cannot confirm cloud-init completion for {name} at {ip}")


def verify_pinned_guest(config, owner, name, ip, *, deadline, wait_for_boot=False):
    """Require the pinned host identity and expected hostname, without repair."""
    if not config.get("ssh_pinned_host_keys"):
        raise ValueError("Guest identity verification requires pinned SSH trust")
    login = orchestration_schema.guest_login_name(name)
    while (remaining := deadline - time.monotonic()) > 0:
        [(output, errors)] = owner.process(
            config, ["hostname"], ssh=f"{login}@{ip}", timeout_seconds=min(10, remaining),
        )
        if not errors:
            if output != [name.replace("_", "")]:
                break
            if wait_for_boot:
                _wait_for_cloud_init(config, owner, name, ip, deadline)
            return
        error_type = m._classify_ssh_error(errors, output)
        retryable = error_type in ("transient", "auth") or (
            error_type is None and any("timed out" in error.lower() for error in errors)
        )
        if not retryable:
            break
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise RuntimeError(f"Cannot verify pinned QEMU guest identity for {name} at {ip}")


_SEAL_BASE_GUEST = """\
set -eu
login=$1
home=$(getent passwd "$login" | cut -d: -f6)
test "$home" = "/home/$login"
usermod -L -e 1970-01-02 -s /usr/sbin/nologin -G '' "$login"
rm -rf -- "$home/.ssh"
rm -f -- /root/.ssh/authorized_keys /root/.ssh/authorized_keys2
rm -f -- /etc/sudoers.d/90-cloud-init-users /etc/ssh/ssh_host_*
cloud-init clean --logs
# Drop the base address for next boot without changing the active SSH connection.
rm -f -- /etc/netplan/50-cloud-init.yaml
rm -rf -- /var/lib/cloud/seed /var/lib/cloud/instances /var/lib/cloud/instance /run/cloud-init
printf 'uninitialized\n' > /etc/machine-id
if [ ! -L /var/lib/dbus/machine-id ]; then rm -f -- /var/lib/dbus/machine-id; fi
"""


def _seal_pinned_base(config, owner, name, ip):
    """Retire the base credentials and static address through the pinned guest connection."""
    if not config.get("ssh_pinned_host_keys"):
        raise ValueError("Base sealing requires pinned SSH trust")
    login = orchestration_schema.guest_login_name(name)
    [(output, errors)] = owner.process(
        config, ["sudo", "-n", "sh", "-c", shlex.quote(_SEAL_BASE_GUEST),
                 "sh", shlex.quote(login)],
        ssh=f"{login}@{ip}", timeout_seconds=60,
    )
    if output or errors:
        raise RuntimeError(f"Cannot seal QEMU base {name}")


def _unlink_seed(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _remove_seed_yaml(config, names, owner=None):
    workspace = os.path.join(config["infrastructure"]["base_path"], ".continuum")
    for name in names:
        for filename in (f"user_data_{name}.yml", f"network_config_{name}.yml"):
            for directory in (workspace, config["tmp_dir"]):
                _unlink_seed(os.path.join(directory, filename))
            if owner is not None and not owner.is_local:
                _unlink_owner_seed(config, owner, os.path.join(workspace, filename))


def _retire_seed_trust(config, retired):
    if not retired:
        return
    path = config["ssh_known_hosts_file"]
    try:
        with open(path, "r", encoding="ascii") as stream:
            previous = stream.readlines()
    except FileNotFoundError:
        return
    remaining = [line for line in previous if line.partition(" ")[0] not in retired]
    if remaining == previous:
        return
    temp = path + ".retiring"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.writelines(remaining)
        os.replace(temp, path)
    finally:
        _unlink_seed(temp)


def _retire_base_seeds(config, entries):
    """Discard stopped bases' controller-side seed artifacts and public trust."""
    retired = set()
    for owner, name, _, _ in entries:
        retired.add(owner.base_ips[owner.base_names.index(name)])
        _unlink_owner_seed(config, owner, _base_image_paths(config, name)["cloud_init"])
    _retire_seed_trust(config, retired)


def scrub_unattached_seeds(config, owner):
    """Scrub only the run's exact seed artifacts with a stable no-attachment proof."""
    if not config.get("ssh_pinned_host_keys"):
        raise ValueError("Seed scrub requires a pinned QEMU workspace")
    uuids = set(_domain_uuids(config, owner))
    transient = set(_domain_uuids(config, owner, "--transient"))
    names, disk_sources = set(), set()
    for uuid in sorted(uuids):
        domains = [_domain_xml(config, owner, uuid)]
        if uuid not in transient:
            domains.append(_domain_xml(config, owner, uuid, "--inactive"))
        for domain in domains:
            names.add(domain.findtext("name"))
            disk_sources.update(_owner_realpaths(
                config, owner, _disk_paths(config, owner, domain, startup=True)))
    if not transient <= uuids or set(_domain_uuids(config, owner)) != uuids:
        raise RuntimeError("QEMU inventory changed before seed cleanup")
    retired = set()
    for bucket in (*_GUEST_BUCKETS, "base"):
        for name, ip in zip(getattr(owner, f"{bucket}_names"), getattr(owner, f"{bucket}_ips")):
            path = _base_image_paths(config, name)["cloud_init"]
            real_path, = _owner_realpaths(config, owner, (path,))
            if not owner.is_local:
                admitted = config.get('qemu_owner_roots', {}).get(owner.name)
                expected = os.path.join(admitted or '', '.continuum', 'images',
                                        os.path.basename(path))
                if admitted is None or real_path != expected:
                    raise RuntimeError(f'Untrusted seed path on {owner.name}: {path}')
            if name not in names and real_path not in disk_sources:
                _remove_seed_yaml(config, (name,), owner)
                _unlink_owner_seed(config, owner, path)
                retired.add(ip)
    _retire_seed_trust(config, retired)


def _verify_base_bindings(config, owner, before, expected):
    observed, problems = bind_new_domains(config, owner, before)
    if problems or set(observed) != set(expected):
        raise RuntimeError("QEMU base domain bindings changed after pinned SSH verification")


def base_image(config, machines, runner=None, *, base_installer=None):
    """Check if a base image already exists, and if not create the image

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
        runner (AnsibleRunner, optional): Shared runner instance for playbook execution.
        base_installer: Scoped callback receiving owner, name, IP and the exact BaseRecipe.
    """
    validate_canonical_base_install(config, machines, base_installer)
    pinned = config.get("ssh_pinned_host_keys", False)
    if runner is None:
        runner = ansible.AnsibleRunner(config, machines)
    replay_slots = [recipe for recipe in config.get('qemu_base_recipes', {}).values()
                    if recipe.variables.get('continuum_enable_mahimahi', False)]
    if replay_slots:
        cache = str(Path(config['infrastructure']['base_path'])/'.continuum/mahimahi')
        inputs = {'mahimahi_cache_dir': cache, 'mahimahi_repo_dir': cache+'/repo',
                  'mahimahi_source_dir': cache+'/source'}
        if any(any(recipe.variables.get(key) != value for key, value in inputs.items())
               for recipe in replay_slots):
            raise ValueError('Canonical replay source preparation requires core-bound cache paths')
        runner.run_playbook('playbooks/infrastructure/qemu_prepare_replay_source.yml',
                            inventory='machine', extra_vars=inputs)
    if pinned and len(machines) > 1:
        for owner in machines:
            _prepare_base_images(config, (owner,), runner, base_installer=base_installer)
        return
    _prepare_base_images(config, machines, runner, base_installer=base_installer)


def _prepare_base_images(config, machines, runner, *, base_installer):
    """Prepare an admitted owner subset with the original coordinator's runner."""
    pinned = config.get('ssh_pinned_host_keys', False)

    logging.info("Check if new base image(s) needs to be created")

    timezone = _controller_timezone()
    expected_by_slot = None
    if "qemu_base_recipes" in config:
        expected_by_slot = {
            name: _expected_base_image_metadata(config, machines, name, timezone=timezone)
            for machine in machines for name in machine.base_names
        }
        rebuild_names, selected_entries = _select_base_image_rebuilds(
            config, machines, timezone=timezone, expected_by_slot=expected_by_slot,
        )
    else:
        rebuild_names, selected_entries = _select_base_image_rebuilds(
            config, machines, timezone=timezone,
        )
    if pinned:
        owner = machines[0]
        selected_names = {name for _, name, _, _ in selected_entries}
        cached = set(owner.base_names) - selected_names
        _remove_seed_yaml(config, cached, owner)
        _retire_seed_trust(config, {
            ip for name, ip in zip(owner.base_names, owner.base_ips) if name in cached
        })
    if not rebuild_names:
        logging.info("Base image(s) are all already present")
        return

    before = set(_domain_uuids(config, machines[0])) if pinned else None
    logging.info("Create base image set via qemu_prepare_base.yml")
    runner.run_playbook(
        "playbooks/infrastructure/qemu_prepare_base.yml",
        inventory="machine",
        extra_vars={
            "continuum_base_images_by_host": orchestration_schema.base_images_by_host(
                machines, rebuild_names
            ),
            **({"qemu_base_source_name": guest_image(
                config["infrastructure"].get("guest_release", "20.04")).qcow2_name}
               if config["infrastructure"].get("guest_release", "20.04") != "20.04" else {}),
        },
    )
    if pinned:
        for owner in machines:
            _remove_seed_yaml(config, [name for selected, name, _, _ in selected_entries
                                      if selected is owner], owner)

    base_ips = []
    for machine, raw_base_name, _normalized_name, _invalid_reason in selected_entries:
        base_ip = machine.base_ips[machine.base_names.index(raw_base_name)]
        path = os.path.join(
            config["infrastructure"]["base_path"],
            ".continuum",
            "domain_%s.xml" % (raw_base_name,),
        )
        command = ["virsh", "--connect", "qemu:///system", "create", path]
        output = _single_process_result(
            _owner_process(machine, config, command),
            "base VM launch on %s" % (machine.name,),
        )
        # virsh adds presentation blank lines; cache-helper responses remain strict.
        launch_output = (
            [line for line in output if line.strip()]
            if all(isinstance(line, str) for line in output)
            else []
        )
        if (
            len(launch_output) != 1
            or not launch_output[0].startswith("Domain ")
            or " created from " not in launch_output[0]
        ):
            raise RuntimeError(
                "Base VM launch on %s returned an invalid response: %r" % (machine.name, output)
            )
        base_ips.append(base_ip)

    if pinned:
        bound, problems = bind_new_domains(config, machines[0], before)
        base_bindings = {domain.name: domain for domain in bound}
        if problems or set(base_bindings) != {name for _, name, _, _ in selected_entries}:
            raise RuntimeError("Cannot bind the exact QEMU base domains before SSH")
        deadline = time.monotonic() + 600
        for owner, name, _, _ in selected_entries:
            verify_pinned_guest(
                config, owner, name, owner.base_ips[owner.base_names.index(name)],
                deadline=deadline, wait_for_boot=True,
            )
    else:
        from infrastructure import infrastructure  # pylint: disable=import-outside-toplevel
        infrastructure.add_ssh(config, machines, base=base_ips)
        deadline = time.monotonic() + 600
        for (_, name, _, _), ip in zip(selected_entries, base_ips):
            _wait_for_cloud_init(config, machines[0], name, ip, deadline)

    # Install software concurrently (infra_only won't get anything installed)
    if expected_by_slot is not None:
        _verify_canonical_base_snapshot(config, machines, selected_entries, timezone,
                                        expected_by_slot)
        _install_canonical_base_recipes(
            config, selected_entries, base_installer,
            before=before, bound=bound if pinned else (),
        )
    else:
        playbooks = _base_install_playbooks_for_base_names(config, machines, rebuild_names)
        if playbooks:
            logging.info("Install software in the base VMs")
            runner.run_playbooks(playbooks, inventory="vms")

    # Install common infrastructure software (netperf + optional Mahimahi)
    if pinned:
        _verify_base_bindings(config, machines[0], before, bound)
    common_playbook = "playbooks/infrastructure/common_base_install.yml"
    common_names = []
    for _, name, _, _ in selected_entries:
        recipe = _canonical_base_recipe(config, name)
        if recipe is None or common_playbook not in recipe.playbooks:
            common_names.append(name)
    if common_names:
        runner.run_playbook(
            common_playbook,
            inventory="vms",
            extra_vars={
                "continuum_common_base_hosts": ":".join(common_names),
                "continuum_enable_mahimahi": _mahimahi_enabled(config),
            },
        )

    if expected_by_slot is None:
        from infrastructure import image_registry  # pylint: disable=import-outside-toplevel
        if image_registry.has_prefetch_requirements(config):
            docker_base_names = image_registry.qemu_preload_base_names(config, rebuild_names)
            image_registry.docker_pull(config, machines, docker_base_names)

    # Reuse the exact timezone resolved before cache invalidation.
    command = ["sudo", "ln", "-sf", timezone, "/etc/localtime"]
    sshs = []
    for machine in machines:
        for ip, name in zip(machine.base_ips, machine.base_names):
            name_r = orchestration_schema.normalized_base_name(name)
            if name_r in rebuild_names:
                ssh = "%s@%s" % (orchestration_schema.guest_login_name(name), ip)
                sshs.append(ssh)

    results = machines[0].process(config, command, ssh=sshs)

    results = _validated_process_results(results, len(sshs), "base VM timezone update")
    for output, error in results:
        if output:
            logging.error("Could not set VM timezone: %s", "".join(output))
            sys.exit(1)
        elif error:
            logging.error("Could not set VM timezone: %s", "".join(error))
            sys.exit(1)

    # Clean the VM
    if pinned:
        transient = set(_domain_uuids(config, machines[0], "--transient"))
        for owner, name, _, _ in selected_entries:
            binding = base_bindings[name]
            if _inspect_local_domain(config, owner, binding.uuid, transient) != binding:
                raise RuntimeError(f"QEMU base identity changed before sealing {name}")
            _seal_pinned_base(config, owner, name, owner.base_ips[owner.base_names.index(name)])
    else:
        for command in (["sudo", "cloud-init", "clean"],
                        ["sudo", "rm", "-f", "--", "/etc/netplan/50-cloud-init.yaml"]):
            results = machines[0].process(config, command, ssh=sshs)
            results = _validated_process_results(results, len(sshs), "base VM cloud-init cleanup")
            for output, error in results:
                ansible.check_output((output, error))

    for machine, raw_base_name, _normalized_name, _invalid_reason in selected_entries:
        target = base_bindings[raw_base_name].uuid if pinned else raw_base_name
        command = ["virsh", "--connect", "qemu:///system", "shutdown", target]
        output = _single_process_result(
            _owner_process(machine, config, command),
            "base VM shutdown on %s" % (machine.name,),
        )
        # Success prose varies by virsh version/locale; confirm actual state below.
        if not all(isinstance(line, str) for line in output):
            raise RuntimeError(
                "Base VM shutdown on %s returned an invalid response: %r" % (machine.name, output)
            )

    _confirm_base_vms_stopped(config, selected_entries)
    if pinned:
        if {domain.uuid for domain in bound}.intersection(_domain_uuids(config, machines[0])):
            raise RuntimeError("A pinned QEMU base domain survived shutdown")
        _retire_base_seeds(config, selected_entries)

    if expected_by_slot is not None:
        _verify_canonical_base_snapshot(config, machines, selected_entries, timezone,
                                        expected_by_slot)
    for machine, raw_base_name, _normalized_name, _invalid_reason in selected_entries:
        marker_options = (
            {"expected": expected_by_slot[raw_base_name]} if expected_by_slot is not None else {}
        )
        _write_base_image_metadata(
            config,
            machines,
            raw_base_name,
            machine=machine,
            timezone=timezone,
            **marker_options,
        )


def launch_vms(config, machines):
    """Launch on the assigned owners without retrying ambiguous mutations."""
    logging.info("Start VMs")
    time.sleep(5)
    owners = tuple(machines)
    # Each active remote create holds a separate SSH connection to its physical owner.
    remote_slots = {owner.name: BoundedSemaphore(4) for owner in owners if not owner.is_local}

    def launch(owner, name):
        path = os.path.join(config["infrastructure"]["base_path"], ".continuum",
                            f"domain_{name}.xml")
        with remote_slots.get(owner.name, nullcontext()):
            _single_process_result(
                owner.process_on_owner(
                    config, ["virsh", "--connect", "qemu:///system", "create", path],
                    timeout_seconds=120,
                ),
                f"Launch of {name} on {owner.name}",
            )

    with ThreadPoolExecutor(max_workers=16) as workers:
        jobs = [
            workers.submit(launch, owner, name)
            for owner in owners
            for name in (owner.cloud_controller_names + owner.cloud_names
                         + owner.edge_names + owner.endpoint_names)
        ]
        for job in jobs:
            job.result()


def start_vms(
    config, machines, runner=None, *, placement_backed=False, fresh_workspace=False,
    base_installer=None,
):
    """Create and launch QEMU cloud and edge VMs

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
        runner (AnsibleRunner, optional): Shared runner instance for playbook execution.
        placement_backed: The owner buckets already contain canonical placements.
        fresh_workspace: The caller has already verified a fresh exclusive workspace.
    """
    validate_canonical_base_install(config, machines, base_installer)
    logging.info("Start VM creation using QEMU")

    if runner is None:
        runner = ansible.AnsibleRunner(config, machines)

    # Delete older VM images
    if not fresh_workspace:
        runner.run_playbook(
            "playbooks/infrastructure/qemu_cleanup.yml",
            inventory="machine",
        )

    # Check if os and base image need to be created, and if so do create them
    os_image(config, machines, runner=runner)
    if base_installer is None:
        base_image(config, machines, runner=runner)
    else:
        base_image(config, machines, runner=runner, base_installer=base_installer)

    # Create VM overlay images for all tiers in one playbook call
    if placement_backed or any(
        config["infrastructure"][f"{tier}_nodes"] for tier in ("cloud", "edge", "endpoint")
    ):
        cloud_vm_nodes_by_host = orchestration_schema.tier_vm_nodes_by_host(machines, "cloud")
        cloud_base_image_by_host = orchestration_schema.tier_base_image_by_host(machines, "cloud")
        edge_vm_nodes_by_host = orchestration_schema.tier_vm_nodes_by_host(machines, "edge")
        edge_base_image_by_host = orchestration_schema.tier_base_image_by_host(machines, "edge")
        endpoint_vm_nodes_by_host = orchestration_schema.tier_vm_nodes_by_host(machines, "endpoint")
        endpoint_base_image_by_host = orchestration_schema.tier_base_image_by_host(
            machines, "endpoint"
        )
        logging.info(
            "QEMU VM image mapping: cloud_nodes=%s cloud_base=%s edge_nodes=%s edge_base=%s endpoint_nodes=%s endpoint_base=%s",
            cloud_vm_nodes_by_host,
            cloud_base_image_by_host,
            edge_vm_nodes_by_host,
            edge_base_image_by_host,
            endpoint_vm_nodes_by_host,
            endpoint_base_image_by_host,
        )
        output, _ = runner.run_playbook(
            "playbooks/infrastructure/qemu_create_vms.yml",
            inventory="machine",
            extra_vars={
                "cloud_vm_nodes_by_host": cloud_vm_nodes_by_host,
                "cloud_base_image_by_host": cloud_base_image_by_host,
                "edge_vm_nodes_by_host": edge_vm_nodes_by_host,
                "edge_base_image_by_host": edge_base_image_by_host,
                "endpoint_vm_nodes_by_host": endpoint_vm_nodes_by_host,
                "endpoint_base_image_by_host": endpoint_base_image_by_host,
            },
        )
        logging.info("qemu_create_vms playbook output:\n%s", "".join(output))

    if config.get("ssh_pinned_host_keys"):
        for owner in machines:
            _remove_seed_yaml(config, owner.cloud_controller_names + owner.cloud_names
                              + owner.edge_names + owner.endpoint_names, owner)
    launch_vms(config, machines)


def start(
    config, machines, *, guests=None, bridge_gateway=None, fresh_workspace=False,
    base_installer=None,
):
    """Manage infrastructure provider QEMU

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
        guests: Optional canonical identities with their individual VM placements.
        bridge_gateway: The checked bridge name and IPv4 gateway, if already known.
        fresh_workspace: The caller has already verified a fresh exclusive workspace.
        base_installer: Scoped callback receiving owner, name, IP and the exact BaseRecipe.
    """
    validate_canonical_base_install(config, machines, base_installer)
    if guests is not None:
        guests = tuple(guests)
        generate.validate_placements(
            (guest.placement for guest in guests),
            cpu_pin=config["infrastructure"].get("cpu_pin"),
        )
        if not fresh_workspace or not config.get("ssh_pinned_host_keys"):
            raise ValueError("Canonical QEMU launch requires fresh, pinned SSH identities")
    config["physical_python_proofs"] = ansible.admit_physical_python(
        config, machines, proofs=config.get("physical_python_proofs"),
    )
    logging.info("Set up QEMU")
    m.gather_ips(config, machines)
    m.gather_ssh(config, machines)

    for machine in machines:
        logging.debug(machine)

    logging.info("Generate configuration files for Infrastructure and Ansible")
    generate.create_keypair(config)
    host_keys = (
        generate.prepare_host_keys(config, machines, guests) if guests is not None else None
    )
    runner = ansible.AnsibleRunner(config, machines)

    inventory_options = {"placement_backed": True} if guests is not None else {}
    ansible.create_inventory_machine(config, machines, **inventory_options)
    ansible.create_inventory_vm(config, machines, **inventory_options)
    ansible.generate_group_vars(
        config,
        machines,
        os.path.join(
            config.get("tmp_dir", os.path.join(config["base"], ".tmp")),
            "inventory_group_vars",
        ),
    )
    ansible.copy(config, machines)

    if guests is None:
        generate.start(config, machines)
    else:
        generate.start(config, machines, guests=guests, bridge_gateway=bridge_gateway,
                       host_keys=host_keys)
        del host_keys
    copy(config, machines)

    logging.info("Setting up the infrastructure")
    if fresh_workspace:
        inventory_options["fresh_workspace"] = True
    if base_installer is not None:
        inventory_options["base_installer"] = base_installer
    start_vms(config, machines, runner=runner, **inventory_options)
    if guests is None:
        from infrastructure import infrastructure  # pylint: disable=import-outside-toplevel
        infrastructure.add_ssh(config, machines)
        deadline = time.monotonic() + 600
        for target in config["cloud_ssh"] + config["edge_ssh"] + config["endpoint_ssh"]:
            name, ip = target.split("@")
            _wait_for_cloud_init(config, machines[0], name, ip, deadline)
