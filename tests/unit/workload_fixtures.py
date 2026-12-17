"""Offline classification and ordinary workload inputs shared by planner and runtime tests."""

from copy import deepcopy
from dataclasses import replace
import hashlib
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
