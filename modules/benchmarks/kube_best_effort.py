"""Check effective Kubernetes BestEffort settings against CRI and containerd."""

from modules.benchmarks import kube_kata_bindings


def check_binding(record, sandbox, containers, config_digest, *, runtime, snapshotter):
    """Require the BestEffort Pod cgroup, minimal CPU shares and lowest OOM priority."""
    kube_kata_bindings.check_specs(record, sandbox, containers, config_digest,
                                   runtime=runtime, snapshotter=snapshotter, qos='besteffort')
    kube_kata_bindings.check_resources(record, sandbox, shares=2, oom=1000)
