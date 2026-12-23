"""Own explicit Columbo node inputs while reusing the Kubernetes lifecycle."""

from collections.abc import Mapping
import hashlib
import json
import re

from infrastructure.qemu.qemu import BaseRecipe
from modules.runtime_dispatch import SoftwareRuntime
from modules.software.kubecontrol.descriptor import _resolve_options
from modules.software.kubecontrol.node_artifact import read_node_manifest, verify_node_artifact
from modules.software.kubernetes import runtime as kubernetes


def accept_kubectl_trace_stderr(stderr: bytes) -> bool:
    """Recognize only the pinned kubectl INFO pair; the caller must check exit status."""
    if not isinstance(stderr, bytes) or not stderr.endswith(b'\n') or b'\r' in stderr:
        return False
    lines = stderr.splitlines()
    if len(lines) != 2:
        return False
    observations = []
    for line, location, code in zip(lines, (b'32', b'38'), (b'0400', b'0402')):
        match = re.fullmatch(
            rb'I((?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])) '
            rb'((?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6})'
            rb' +([1-9][0-9]*) kubectl\.go:' + location
            + rb'\] %!s\(int64=([1-9][0-9]{18})\) \[CONTINUUM\] ' + code, line,
        )
        if match is None:
            return False
        observations.append(match.groups())
    first, last = observations[0], observations[1]
    return (first[2] == last[2] and 0 < int(first[3]) <= int(last[3]) <= 2**63 - 1)


def accept_kubectl_apply_stderr(stderr: bytes, expected_job: str) -> bool:
    """Recognize the pinned single-Job apply records after the caller checks exit status."""
    if (not isinstance(expected_job, str)
        or re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,251}[a-z0-9])?', expected_job) is None
        or not isinstance(stderr, bytes) or not stderr.endswith(b'\n') or b'\r' in stderr):
        return False
    lines = stderr.splitlines()
    if len(lines) != 3:
        return False
    records = (
        (b'kubectl.go:32', b'0400'),
        (b'apply.go:678', b'0401 job='+expected_job.encode('ascii')),
        (b'kubectl.go:38', b'0402'),
    )
    observations = []
    for line, (location, event) in zip(lines, records):
        match = re.fullmatch(
            rb'I(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01]) '
            rb'(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6}'
            rb' +([1-9][0-9]*) '+re.escape(location)
            + rb'\] %!s\(int64=([1-9][0-9]{18})\) \[CONTINUUM\] '
            + re.escape(event), line,
        )
        if match is None:
            return False
        observations.append((match[1], int(match[2])))
    return (len({pid for pid, _epoch in observations}) == 1
            and 0 < observations[0][1] <= observations[1][1]
            <= observations[2][1] <= 2**63 - 1)


def source_version(source):
    """Keep the explicit version from either prepared source metadata representation."""
    version = source["version"]
    if not version.startswith("v"):
        matches = re.findall(r"^KUBE_GIT_VERSION='([^'\n]+)'$", version, re.MULTILINE)
        if len(matches) != 1:
            raise ValueError("Expected one explicit source Kubernetes version")
        version, = matches
    if not re.fullmatch(r"v1\.27\.0(?:[-+][A-Za-z0-9.+-]+)?", version):
        raise ValueError("kubecontrol requires explicit Kubernetes 1.27.0 source version")
    return version


def preflight(experiment, plan, selection, actions):
    """Keep the installed kubecontrol identity and the existing scoped contracts."""
    options = dict(selection.config)
    pins = options.get("image_pins")
    if isinstance(pins, Mapping):
        options["image_pins"] = {
            role: dict(pin) if isinstance(pin, Mapping) else pin for role, pin in pins.items()
        }
    _resolve_options(options, "kubecontrol", "options")
    kubernetes.preflight(experiment, plan, selection, actions)


def base_recipe(selection, registry_authority):
    """Verify operator inputs before the provider may prepare or reuse a base."""
    artifact = verify_node_artifact(selection.config["node_artifact"])
    stock = kubernetes.base_recipe(selection, registry_authority)
    source = json.dumps(artifact.source, sort_keys=True, separators=(",", ":"))
    variables = {
        **stock.variables,
        "rm_k8s_binary_override_tarball_path": str(artifact.archive),
        "rm_kubecontrol_node_archive_sha256": artifact.sha256,
        "rm_kubecontrol_node_manifest_sha256": selection.config["node_artifact"]["manifest_sha256"],
        "rm_kubecontrol_node_source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "rm_kubecontrol_node_members_json": json.dumps(artifact.member_hashes, sort_keys=True),
        "rm_kubecontrol_node_native_json": json.dumps(artifact.native_requirements, sort_keys=True),
        "rm_kubecontrol_node_expected_version": source_version(artifact.source),
    }
    return BaseRecipe(("modules/software/kubecontrol/base.yml", stock.playbooks[1]), variables)


def prepare(context):
    """Use admitted custom images in the existing inventories and native readiness."""
    artifact = read_node_manifest(context.selection.config["node_artifact"])
    return kubernetes.prepare(
        context, expected_binary_version=source_version(artifact.source),
        kubectl_stderr_policy=accept_kubectl_trace_stderr,
    )


RUNTIME = SoftwareRuntime("kubecontrol", preflight, base_recipe, prepare)
