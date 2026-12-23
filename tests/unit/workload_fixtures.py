"""Offline classification and ordinary workload inputs shared by planner and runtime tests."""

from copy import deepcopy
from dataclasses import replace
import hashlib
import importlib
from pathlib import Path
import tempfile

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from modules.software.kubernetes.runtime_assets import FLANNEL_MANIFEST_SHA256


_ROOT = Path(__file__).resolve().parents[2]
_CASE = _ROOT / "configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml"
_LEAF = "sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f"
_CONFIG = "sha256:b116e155074440ffd9e449559433feb4cd2341eb3554b1da1c638c976e56451d"


def pilot_pin_fixture():
    """Return synthetic immutable pins without retaining temporary public pilot inputs."""
    def pin(repository, label):
        digest = "sha256:" + hashlib.sha256(label.encode()).hexdigest()
        return {"source_ref": f"{repository}@{digest}", "config_digest": digest}

    kube_names = (
        "kube-proxy", "kube-controller-manager", "kube-scheduler", "kube-apiserver",
        "etcd", "coredns", "pause",
    )
    kube = {
        name: pin("registry.k8s.io/" + ("coredns/coredns" if name == "coredns" else name), name)
        for name in kube_names
    }
    benchmark = {
        name: pin("docker.io/example/image-classification", name)
        for name in ("publisher", "subscriber")
    }
    return kube, benchmark


def classification_experiment():
    """Resolve the Kubernetes example with the worker as the selected subscriber."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "experiment.yaml"
        source = yaml.safe_load(_CASE.read_bytes())
        source["benchmark"]["assign_to"]["match"]["role"] = "worker"
        path.write_text(yaml.safe_dump(source), encoding="utf-8")
        return resolve_experiment(path)


def pinned_classification(experiment=None):
    """Bind synthetic Kubernetes and workload pins to a fresh or caller-selected experiment."""
    kube, vision = pilot_pin_fixture()
    if experiment is None:
        experiment = classification_experiment()
    k8s, endpoint = experiment.software
    benchmark = experiment.benchmark
    return replace(
        experiment,
        software=(replace(k8s, config={
            **k8s.config, "image_pins": kube,
            "flannel_manifest_sha256": FLANNEL_MANIFEST_SHA256,
        }), endpoint),
        benchmark=replace(benchmark, config={**benchmark.config, "image_pins": vision}),
    )


class KernelResources:
    """Collect and verify guest observations against synthetic proc and cgroup files."""

    def __init__(self, case):
        self.module = importlib.import_module("modules.benchmarks.kernel_resources")
        # pylint: disable-next=consider-using-with
        self.root = Path(case.enterContext(tempfile.TemporaryDirectory()))
        self.proc, self.cgroups = self.root / "proc", self.root / "cgroups"
        self.cid, self.pod = "a" * 64, "00000000-0000-0000-0000-000000000001"
        self.path = ("/kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod"
                     + self.pod.replace("-", "_") + ".slice/cri-containerd-" + self.cid + ".scope")
        self.request = {"pid": 123, "container_id": self.cid, "runtime": "cri", "pod_uid": self.pod}
        for name in ("self", "1"):
            directory = self.proc / name / "ns"
            directory.mkdir(parents=True)
            (directory / "cgroup").symlink_to("cgroup:[42]")
        (self.proc / "self/mountinfo").write_text(
            "42 1 0:28 / /sys/fs/cgroup rw - cgroup2 cgroup rw\n")
        (self.proc / "123").mkdir()
        (self.proc / "123/stat").write_text(
            "123 (command with ) spaces) S " + "0 " * 18 + "321 " + "0 " * 30 + "\n")
        (self.proc / "123/cgroup").write_text("0::" + self.path + "\n")
        leaf = self.cgroups / self.path.lstrip("/")
        leaf.mkdir(parents=True)
        for directory in (leaf, *leaf.parents):
            if directory == self.cgroups:
                break
            (directory / "cpu.max").write_text("max 100000\n")
            (directory / "memory.max").write_text("max\n")
        (leaf / "cpu.max").write_text("100000 100000\n")
        (leaf / "memory.max").write_text("1073741824\n")
        (leaf / "cpu.stat").write_text(
            "usage_usec 200\nuser_usec 150\nsystem_usec 50\nnr_periods 3\n"
            "nr_throttled 1\nthrottled_usec 5\n")
        (leaf / "memory.current").write_text("2048\n")
        (leaf / "memory.events").write_text("low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n")
        self.leaf = leaf
        self.allocation = {"cpu_millicores": 1000, "memory_bytes": 2**30}

    def collect(self):
        """Test-only roots never enter the guest command's JSON request contract."""
        return self.module.collect(self.request, proc_root=self.proc, cgroup_root=self.cgroups)

    def verify(self, record):
        """Bind the native request and actual kernel limits to explicit resource units."""
        return self.module.verify(record, self.request, self.allocation)


class OrdinaryWorkload:
    """Keep the composed files available until the owning test finishes."""

    def __init__(self, case):
        # pylint: disable-next=consider-using-with
        self.directory = Path(case.enterContext(tempfile.TemporaryDirectory()))
        self.source = yaml.safe_load(_CASE.read_bytes())
        self.source["use"].pop("software")
        clusters = self.source["infrastructure"]["clusters"]
        other_endpoint = deepcopy(clusters[1])
        other_endpoint["id"] = "endpoint-2"
        other_endpoint["resources"]["vms"]["count"] = 1
        clusters[1]["resources"]["vms"]["count"] = 1
        clusters.append(other_endpoint)
        self.source["software"] = {"modules": [{
            "id": "endpoint-runtime", "type": "endpoint_runtime",
            "assign_to": {"match": {"cluster": "endpoint-1"}}, "config": {},
        }]}
        self.source["benchmark"] = {
            "id": "ordinary-proof", "type": "ordinary_workload",
            "assign_to": {"match": {"cluster": "endpoint-1"}},
            "config": {
                "argv": ["/bin/echo", "continuum-ordinary"],
                "timeout_seconds": 15,
                "image_pins": {"workload": {
                    "source_ref": f"docker.io/library/busybox@{_LEAF}", "config_digest": _CONFIG,
                }},
            },
        }

    def write_yaml(self, name, document):
        """Write a private experiment or profile beside its related inputs."""
        path = self.directory / name
        path.write_text(yaml.safe_dump(document), encoding="utf-8")
        return path

    def resolve(self, source=None):
        """Resolve the fixture through canonical descriptor discovery."""
        source = deepcopy(self.source if source is None else source)
        software = source.pop("software")
        source["use"]["software"] = "software.yaml"
        self.write_yaml("software.yaml", {
            "schema_version": 1, "kind": "ContinuumSoftware", "software": software,
        })
        return resolve_experiment(self.write_yaml("experiment.yaml", source))
