"""Fresh instrumented software options and kubectl observations for offline tests."""

from pathlib import Path

from modules.software.kubecontrol import descriptor
from modules.software.kubernetes.runtime_assets import KUBE_IMAGE_SLOTS


KUBECTL_TRACE = (
    b'I1116 23:50:34.594472    8318 kubectl.go:32] '
    b'%!s(int64=1794869434594450218) [CONTINUUM] 0400\n'
    b'I1116 23:50:34.643012    8318 kubectl.go:38] '
    b'%!s(int64=1794869434642997569) [CONTINUUM] 0402\n'
)
APPLY_JOB = 'kata-73c2507165794d8e81e6ceedd760c0f0-warmup'
KUBECTL_APPLY_TRACE = (
    b'I1117 06:20:51.719112   15846 kubectl.go:32] '
    b'%!s(int64=1794892851719092642) [CONTINUUM] 0400\n'
    b'I1117 06:20:52.389466   15846 apply.go:678] '
    b'%!s(int64=1794892852389445687) [CONTINUUM] 0401 job='
    + APPLY_JOB.encode() + b'\n'
    b'I1117 06:20:52.408003   15846 kubectl.go:38] '
    b'%!s(int64=1794892852407988645) [CONTINUUM] 0402\n'
)


def control_options():
    """Create the seven synthetic Kubernetes image pins and node artifact references."""
    instrumented = {"kube-apiserver", "kube-controller-manager", "kube-scheduler", "kube-proxy"}
    return {
        "node_artifact": {"archive": "/private/node.tar.gz", "sha256": "a" * 64,
                          "manifest": "/private/expected.json", "manifest_sha256": "b" * 64},
        "image_pins": {role: {
            "source_ref": (f"oci-archive:/private/{role}.tar" if role in instrumented
                           else f"registry.k8s.io/{repository}") + "@sha256:" + "c" * 64,
            "config_digest": "sha256:" + "d" * 64,
        } for role, repository, _tag, _controller in KUBE_IMAGE_SLOTS},
    }


def control_config(options):
    """Resolve the same kubecontrol options as a parsed configuration."""
    return descriptor.DESCRIPTOR.resolve_options(options, Path("test.yaml"), "options")


def kata_options(runtime="kata-qemu", metrics=False):
    """Return fresh inputs for a selected Kata or runc runtime."""
    options = {**control_options(), "runtime": runtime,
               "runtime_filesystem": "overlayfs"}
    if runtime in ("kata-qemu", "kata-fc"):
        options["kata_artifact"] = {"archive": "/private/kata.tar.xz", "sha256":
            "266c906222c85b67867dea3c9bdb58c6da0b656be3a29f9e0bed227c939f3f26"}
        options["image_pins"]["jaeger"] = {
            "source_ref": "jaegertracing/all-in-one@sha256:"
                          "232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf",
            "config_digest": "sha256:"
                             "fff73fa2c692ad543c12e1a356e6f6783d60858430e08841eb3cccb04d8bf1f6"}
    if runtime == 'kata-fc':
        options['runtime_filesystem'] = 'devmapper'
    if metrics:
        options["resource_metrics"] = {"kubelet_insecure_tls": True}
        options["image_pins"]["metrics-server"] = {
            "source_ref": "registry.k8s.io/metrics-server/metrics-server@sha256:"
                          "78e46b57096ec75e302fbc853e36359555df5c827bb009ecfe66f97474cc2a5a",
            "config_digest": "sha256:"
                             "48d9cfaaf3904a3821b1e71e50d7cbcf52fb19d5286c59e0f86b1389d189b19c"}
    return options
