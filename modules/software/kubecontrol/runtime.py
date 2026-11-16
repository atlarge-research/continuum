"""Own explicit Columbo node inputs while reusing the Kubernetes lifecycle."""

from collections.abc import Mapping
import hashlib
import json
import re

from infrastructure.qemu.qemu import BaseRecipe
from modules.runtime_dispatch import SoftwareRuntime
from modules.software.kubecontrol.descriptor import _resolve_options
from modules.software.kubecontrol.node_artifact import verify_node_artifact
from modules.software.kubernetes import runtime as kubernetes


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
    artifact = verify_node_artifact(context.selection.config["node_artifact"])
    return kubernetes.prepare(context, expected_binary_version=source_version(artifact.source))


RUNTIME = SoftwareRuntime("kubecontrol", preflight, base_recipe, prepare)
