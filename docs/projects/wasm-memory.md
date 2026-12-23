# R12 · Memory Efficient WebAssembly Containers

The [Intel4EC 2025 paper, Tables I–II and Section V](https://atlarge-research.com/pdfs/mjansen-wasm-2025.pdf#page=4) compares WAMR embedded in crun with other WebAssembly engines, containerd shims and two Python controls. Use the [project inputs](../../projects/wasm-memory) to run one application container per Pod on one Kubernetes worker and regenerate Figures 3–10 from your own measurements.

The [catalog](../../projects/wasm-memory/cases.json) retains all 27 configurations from the [published matrix](../development/reproduction_inventory.md#r12-webassembly-paper). Startup and memory use separate Jobs. Select one successful run per available configuration for each pass.

| Pass | 10 Pods | 100 Pods | 400 Pods | Use |
| --- | ---: | ---: | ---: | --- |
| Timed startup | 9 | — | 8 | Figures 8 and 9 |
| Functional startup | — | 9 | — | Original applications start and complete |
| Memory | 9 | 9 | 8 | Figures 3–7 and 10, stock Metrics Server and Linux |

**Missing at 400 Pods.** The project retains the [shim/Wasmer startup YAML](../../projects/wasm-memory/r12-shim-wasmer-pods400.yaml) only. None of the [nine attempts](../rework_kickoff.md#r12-coverage) verified all 400 original applications. Some timed out and others lacked complete logs. The cause remains unknown. VM teardown passed, but workload cleanup remains unverified for applications whose processes could not be identified. Leave both measurements and the incomplete Figure 10 mean visibly missing. A modified configuration cannot fill this gap.

## Profiles and capacity

Work from the repository root with Python 3.12 and `python3 -m pip install -r requirements.txt`. The cases create real VMs and need private profiles and artifacts. Follow [host admission and isolation](../guides/smoke_runner_isolation.md#canonical-multi-host-admission) before launch. Reserve an exclusive workspace, registry port and non-overlapping guest and base addresses. Check the bridge, routes, shared network and existing workloads. Keep profiles, results and raw evidence private and outside Git.

1. Create [the QEMU environment](../guides/configuration_reference.md#configure-the-qemu-environment) at `~/.continuum/configs/profiles/environment/wasm-r12-local.yaml`. Set `guest_release: '22.04'`, `cpu_pin: true`, `delete_on_exit: true` and `netperf: false`. Leave network emulation off. Allow for a controller and worker with eight pinned vCPUs, full quota and 100 GiB each, plus host overhead and disk space for the images.
2. Copy the [R03 template](../../configs/profiles/software/kubecontrol.yaml) to `~/.continuum/configs/profiles/software/columbo-r03-local.yaml`. Set the six [private paths](columbo_on_continuum.md#provenance-and-retrieval) for the node archive, manifest and four matching component images. Preserve the digests and `oci-archive:` prefixes. The [profile recipe](#create-the-software-profiles) adds stock Metrics Server. It needs no R04 or Kata archives.
3. Collect the files for the arms you plan to run in one private local directory on the CLI host. Set `runtime_files` to that directory. Use the library and shim basenames below and `libyajl.so.2` for every crun variant. Use `crun_exec` for Python and [rebuild crun](#rebuild-embedded-crun) for the four embedded engines.

| Arm in the YAML filename | Records | Inputs |
| --- | --- | --- |
| `crun-wamr` | `crun`, `libiwasm`, `libyajl` | `crun-wamr` and recovered `wamr/libiwasm.so` saved as `libiwasm.so` |
| `crun-wasmtime` | `crun_wasmtime`, `libwasmtime`, `libyajl` | `crun-wasmtime` and `libwasmtime.so` from the full Wasmtime 23.0.1 C API |
| `crun-wasmer` | `crun_wasmer`, `libwasmer`, `libyajl` | `crun-wasmer` and `libwasmer.so` from full Wasmer 4.3.5 |
| `crun-wasmedge` | `crun_wasmedge`, `libwasmedge`, `libyajl` | `crun-wasmedge` and WasmEdge 0.14.0, with `libwasmedge.so.0.1.0` staged as a regular `libwasmedge.so.0` |
| `shim-wasmtime`, `shim-wasmer`, `shim-wasmedge` | Only `shim_wasmtime`, `shim_wasmer` or `shim_wasmedge` respectively | Download the corresponding shim from the thesis repository · [Wasmtime](https://media.githubusercontent.com/media/macko99/continuum_wasm/914e52e634e5bab85fe1f449395b93ebb5dcbc28/resource_manager/kubecontrol/cloud/containerd-shim-wasmtime-v1) · [Wasmer](https://media.githubusercontent.com/media/macko99/continuum_wasm/914e52e634e5bab85fe1f449395b93ebb5dcbc28/resource_manager/kubecontrol/cloud/containerd-shim-wasmer-v1) · [WasmEdge](https://media.githubusercontent.com/media/macko99/continuum_wasm/914e52e634e5bab85fe1f449395b93ebb5dcbc28/resource_manager/kubecontrol/cloud/containerd-shim-wasmedge-v1) |
| `crun-python` | `crun_python`, `libyajl` | Recovered `crun_exec` |
| `runc-python` | None | Default runc |

Save the selected shim under its linked name, for example `containerd-shim-wasmtime-v1`. Compare its size and `sha256sum` with `provenance.recovered_nine` in the [catalog](../../projects/wasm-memory/cases.json) before use. The [Git tree](https://github.com/macko99/continuum_wasm/tree/914e52e634e5bab85fe1f449395b93ebb5dcbc28/resource_manager/kubecontrol/cloud) stores small LFS pointers. The links above serve the binaries. The Wasmer shim reports 4.1.2 and the WasmEdge shim’s native version remains uncertain.

For `crun_exec` and `wamr/libiwasm.so`, request a verified copy from an authorized operator and check the archive members, sizes and hashes in `provenance.companions`. The catalog identifies the original author ZIP. Its `provenance.source_build_candidates` records the historical recovery effort. For WAMR, supply the rebuilt `crun-wamr` and recovered `libiwasm.so` separately. Use the recovered `crun_exec` only for the Python control. Confirm redistribution rights separately.

[Maciej Kozub’s 2024 thesis](https://www.msjansen.com/assets/pdf/education/2024-mkozub-msc_thesis.pdf#page=70) and the [archived selector](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/application/empty/empty.py#L21-L24) name `macko99vu/wasmrust` and `macko99vu/pythonbase`. The paper describes C. The recovered Wasm image runs a Rust WASI payload whose greetings and configurable sleep match [Listing 4.7](https://www.msjansen.com/assets/pdf/education/2024-mkozub-msc_thesis.pdf#page=40). Use the [pinned images](../../modules/benchmarks/wasm_memory/descriptor.py). Only Python controls allow a private `oci-archive:` location with identical leaf and configuration digests.

For the recovered Python control, the BuildKit index for `python:3.9-slim` selects `docker.io/library/python@sha256:2e1f1541f093ecfd3bda3388cedeb5034e73cfe0d36a124d55744ae926fa6be0` on Linux/amd64. Its five layers match the first five of the seven workload layers. The catalog records the payload hashes for `/app/app.py` and `/main.wasm`. The original build contexts and redistribution rights remain unresolved.

Before dense runs check capacity after system workloads, Flannel addresses in the allocated /22, cache isolation, free memory, disk space, inodes and Linux task limits including parent cgroups. At 400 Pods the startup requests alone total six CPUs and 78.125 GiB. The 6,400-task admission floor for `wasm_runtime` cannot guarantee enough threads.

### Rebuild embedded crun

Set `inputs` to a private directory containing the 20 regular files named in [inputs.json](../../projects/wasm-memory/crun/inputs.json). Use an approved archive or download the files by their manifest names from the repository root.

```sh
umask 077
inputs=$(mktemp -d) && python3 - "$inputs" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

pins = json.loads(Path("projects/wasm-memory/crun/inputs.json").read_bytes())
for name, item in pins.items():
    with (Path(sys.argv[1])/name).open("xb") as target:
        subprocess.run(["curl", "-q", "-fsSL", "--proto", "=https", item["url"]],
                       stdout=target, check=True)
PY
```

Use a separate Linux amd64 build environment with the Python requirements above. The verified build used Ubuntu 20.04, GCC `9.4.0-1ubuntu1~20.04.2`, binutils `2.34-6ubuntu1.11`, libc6-dev `2.31-0ubuntu9.18`, linux-libc-dev `5.4.0-216.236`, libseccomp-dev `2.5.1-1ubuntu1~20.04.2`, Autoconf 2.69, Automake 1.16.1, Libtool 2.4.6, GNU Make 4.2.1, pkg-config 0.29.1, Git, GNU patch, dpkg-deb and system Python 3.8.10.

Run this block in Bash. The [builder](../../projects/wasm-memory/crun/build.py) verifies the inputs and patches and writes all four executables only if they match the guest hashes. Extract the full Wasmtime library and the regular files behind the WasmEdge and YAJL links.

```bash
private=$(mktemp -d) && (
    set -eCu -o pipefail
    umask 077
    PYTHONPATH=. python3 projects/wasm-memory/crun/build.py --inputs "${inputs:?Set the input directory}" --output "$private/bin"
    tar -xOf "$inputs/wasmtime-v23.0.1-x86_64-linux-c-api.tar.xz" \
        wasmtime-v23.0.1-x86_64-linux-c-api/lib/libwasmtime.so > "$private/bin/libwasmtime.so"
    tar -xOf "$inputs/wasmer-4.3.5-linux-amd64.tar.gz" lib/libwasmer.so > "$private/bin/libwasmer.so"
    tar -xOf "$inputs/WasmEdge-0.14.0-ubuntu20.04_x86_64.tar.gz" \
        WasmEdge-0.14.0-Linux/lib/libwasmedge.so.0.1.0 > "$private/bin/libwasmedge.so.0"
    dpkg-deb --fsys-tarfile "$inputs/libyajl2_2.1.0-3ubuntu0.20.04.1_amd64.deb" |
        tar -xOf - ./usr/lib/x86_64-linux-gnu/libyajl.so.2.1.0 > "$private/bin/libyajl.so.2"
)
```

Only after the block succeeds, transfer the required executables and libraries from `$private/bin` to `$runtime_files` on the CLI host. Compare sizes and SHA-256 hashes with the [runtime pins](../../modules/software/wasm_runtime/descriptor.py). Obtain `libiwasm.so` for WAMR and `crun_exec` for Python [separately](#profiles-and-capacity).

Start with clean guests. The [installer](../../modules/software/wasm_runtime/check_runtime.py) checks trusted paths and prevents competing handlers. The current executables look under the guest installation prefix for extra handlers. Earlier builds searched temporary build paths. WAMR runs on a joined thread whose stack can affect memory use. Preserve upstream notices including [libcrun’s LGPL 2.1 or later](../../projects/wasm-memory/crun/COPYING.libcrun) and YAJL’s ISC attribution. Original build contexts and redistribution rights remain unresolved.

### Create the software profiles

From the repository root, write the nine named profiles once. The example uses [the runtime pins](../../modules/software/wasm_runtime/descriptor.py) and the [stock Metrics Server settings](kube_kata_on_continuum.md#resource-metrics-for-r04). The latter skip kubelet certificate verification. Use them only on an isolated test cluster. The command stops at an existing profile without overwriting it. To generate only the profiles you need, replace the tuple in `for arm` with a list such as `["runc-python", "crun-wamr"]`.

```sh
umask 077
python3 - "${runtime_files:?Set the local runtime directory}" <<'PY'
from pathlib import Path
import sys
import yaml
from modules.software.wasm_runtime.descriptor import ARTIFACTS

profiles = Path.home()/".continuum/configs/profiles/software"
inputs = Path(sys.argv[1]).resolve(strict=True)

def config(path):
    return yaml.safe_load(path.read_text())["software"]["modules"][0]["config"]

r03 = config(profiles/"columbo-r03-local.yaml")
stock = config(Path("configs/profiles/software/kube-kata.yaml"))
kube = dict(kube_version="v1.27.0", kube_deployment="pod", cache_worker=True,
            runtime="runc", runtime_filesystem="overlayfs",
            pod_capacity={"max_pods": 500, "node_cidr_prefix": 22},
            node_artifact=r03["node_artifact"], resource_metrics=stock["resource_metrics"],
            image_pins={**r03["image_pins"], "metrics-server": stock["image_pins"]["metrics-server"]})

def module(name, kind, options):
    return dict(id=name, type=kind, assign_to={"match": {"tier": "cloud"}}, config=options)

for arm in ("runc-python", *ARTIFACTS):
    case = Path("projects/wasm-memory")/f"r12-{arm}-pods010.yaml"
    profile = yaml.safe_load(case.read_text())["use"]["software"]
    modules = [module("maintained-runc", "kube_kata", kube)]
    if arm in ARTIFACTS:
        files = {}
        for key, item in ARTIFACTS[arm].items():
            name = item.name
            if name == "crun":
                name = "crun_exec" if arm == "crun-python" else arm
            files[key] = dict(path=str(inputs/name), sha256=item.sha256)
        owner = "wamr" if arm == "crun-wamr" else arm.removeprefix("shim-")
        modules.append(module(owner, "wasm_runtime", files))
    document = dict(kind="ContinuumSoftware", schema_version=1, software={"modules": modules})
    with (profiles/(profile+".yaml")).open("x") as stream:
        yaml.safe_dump(document, stream, sort_keys=False)
PY
```

Plan one case for the generated profile, for example WAMR. Planning checks configuration offline. Execution also verifies the selected runtime files before provisioning.

```sh
python3 continuum.py projects/wasm-memory/r12-crun-wamr-pods010.yaml --plan
```

## Running and reporting Figures 3–10

Choose `r12-<arm>-pods<density>.yaml` for startup or `r12-<arm>-memory-pods<density>.yaml` for memory, using `010`, `100` or `400`. Start with ten Pods. For example, set `results` to a dedicated absolute path outside the workspace and run the [WAMR startup case](../../projects/wasm-memory/r12-crun-wamr-pods010.yaml).

```sh
python3 continuum.py projects/wasm-memory/r12-crun-wamr-pods010.yaml --output-dir "$results"
```

Use fresh guests, a distinct `base_path` and separate output for each invocation. Keep the entire run directory containing the result file printed by the CLI. Check physical placement, VM teardown, registry cleanup and protected inventory separately before releasing the allocation. Preserve failed attempts and unresolved cleanup even if another run succeeds.

The [project readers](../../projects/wasm-memory/results.py) match the experiment, recorded profiles, common software and guest builds. Use Ubuntu 22.04 amd64 guests with matching kernels, containerd 1.7.27 and kubelet and kube-proxy v1.27.0. Run each startup density on a single physical host and all 26 memory cases on one host. Keep workspaces, run IDs, guest UUIDs, boot IDs and Node UIDs distinct. Hold hardware, pre-pull policy and measurement settings constant within a comparison. Report any host differences between figures.

In Bash, put the selected run directories into arrays `startup10`, `startup400` and `memory` with 9, 8 and 26 entries respectively. Use an existing private parent `$figures` outside every input. Each command creates a new directory.

```bash
PYTHONPATH=. python3 projects/wasm-memory/startup_results.py --output-dir "$figures/startup10" "${startup10[@]}"
PYTHONPATH=. python3 projects/wasm-memory/startup_results.py --output-dir "$figures/startup400" "${startup400[@]}"
PYTHONPATH=. python3 projects/wasm-memory/memory_figures.py --output-dir "$figures/memory" "${memory[@]}"
```

Keep the PDFs together with each `analysis.json`, original runs and source revisions. Report the hardware, software, method, coverage, exclusions and limitations beside the [published plot inputs](https://github.com/atlarge-research/2025-wasm-plots/blob/e2dc2ef1f0678703e1c1eb92076f15cf36a03f5d/data.py). Explain agreements, differences and uncertain comparisons. Reuse applicable development evidence. Regenerate the selected outputs once on the [final candidate](../development/rework_milestone_release_plan.md#5-exact-candidate-acceptance).

## Startup evidence

The [benchmark](../../modules/benchmarks/wasm_memory/runtime.py) verifies the pre-pulled image and uses fixed Job completions in place of the [archived workqueue](https://github.com/atlarge-research/continuum/tree/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/configuration/wasm) and ten-second cache workload. Startup requests 15m CPU and 200 MiB per application with a 60-second hold. Every original Pod must run the selected image and runtime on the worker, without replacement or restart, and complete with exit zero.

Startup runs skip memory sampling. The software installation still checks Metrics Server readiness and the dense cases check worker capacity. The [startup reader](../../projects/wasm-memory/startup_results.py) checks the saved [runtime evidence](../../modules/benchmarks/wasm_memory/replay.py) and rejects held results. Figures 8–9 measure from Job submission to the last of the original applications’ first Hello frames. The [lower bound](../../modules/benchmarks/wasm_memory/startup_clock.py) subtracts the latest possible submission from the latest lower Hello bound. The upper bound subtracts the earliest submission from the latest upper Hello bound. These intervals include clock and submission uncertainty and logging delay. JSON preserves nanoseconds and labels round outwards to milliseconds. The 100-Pod runs check functionality only. A peak Running count or successful completion cannot establish simultaneous occupancy.

For both passes, cleanup requires deletion guarded by the Job UID, absence of the Job, its Pods and their runtime sandboxes, and absence of the original process generations on the same worker boot. Incomplete runtime bindings leave workload cleanup unverified even after successful VM teardown.

## WAMR startup at 400 Pods

An [early attempt](../development/rework_release_handoff.md#wamr400-startup-hold) lost access to a process after the container runtime reported it Running. The cause remains unknown. A [later run](../rework_kickoff.md#r12-coverage) verified all 400 original starts and exits, 1,200 process absences and teardown. Keep the two outcomes separate.

## Memory windows and replay

Memory Jobs use `sleep_time: 6000` and no container resource requests. The benchmark measures 80 seconds idle, then 150 seconds under load at ten Pods or 160 seconds at 100 and 400. It deliberately deletes the Job after measurement. Expect zero natural completions.

The [memory reader](../../projects/wasm-memory/memory_results.py) checks the [saved observations](../../modules/benchmarks/wasm_memory/dense_memory_replay.py), both phases and cleanup. All original applications must run concurrently through load. It matches runtime, logs, container lifetimes and processes on both sides of the window, with membership watches at ten Pods and unchanged Job and Pod identities and object versions at 100 and 400. These checks support occupancy under normal kubelet and containerd management. They cannot establish uninterrupted scheduling or exact metrics collection times.

The reader selects attempts where Linux reads and all required [Metrics API intervals](https://kubernetes.io/docs/reference/external-api/metrics.v1beta1/) fit jointly within the provisional phase bounds. It needs at least two advancing timestamps for the worker in each phase and for every application during load. It counts every eligible Linux acquisition and counts identical repeats of each metrics timestamp once per source and phase. The [sampling checks](../../modules/benchmarks/wasm_memory/memory_clock.py) preserve exclusions and reject insufficient observations. Keep settings consistent across arms at each density.

The [memory figures](../../projects/wasm-memory/memory_figures.py) compare embedded engines (3–4), shims with WAMR (5) and Python with WAMR (6–7). Use signed differences of arithmetic means in bytes, divided by the original container count and 1,048,576 to give MiB per container.

- Kubernetes uses the worker NodeMetrics working set under load minus idle.
- Linux uses the worker’s `free --bytes` free column at idle minus load.

Both estimates include background activity. The [thesis](https://www.msjansen.com/assets/pdf/education/2024-mkozub-msc_thesis.pdf#page=45) also measures the worker using `kubectl top node` and `free`. PodMetrics is separate. Average loaded readings within each container, then weight containers equally. Figure 10 weights the three densities equally for each worker estimate. A missing density leaves the mean missing.

The [thesis data](https://github.com/macko99/plots_master/blob/cb02f92e50ba9bbed6c465cbe4799b505c637894/data.py) and the [identical paper data](https://github.com/atlarge-research/2025-wasm-plots/blob/e2dc2ef1f0678703e1c1eb92076f15cf36a03f5d/data.py#L22-L36) record zeros for all three shims at 400 Pods in the Kubernetes series. The [thesis reports unavailable metrics](https://www.msjansen.com/assets/pdf/education/2024-mkozub-msc_thesis.pdf#page=52). The [original Figure 10 calculation](https://github.com/atlarge-research/2025-wasm-plots/blob/e2dc2ef1f0678703e1c1eb92076f15cf36a03f5d/plot12.py#L10-L26) excludes these placeholders, averaging two densities for Kubernetes and three for Linux. Our three-density Kubernetes means for shim/Wasmtime and shim/WasmEdge therefore cover a different set of deployments.

### Development memory comparisons

The [development series](../rework_kickoff.md#r12-coverage) ran on node2, a 20-core Xeon Silver 4210R host with Ubuntu 22.04. It used the earlier crun builds for 17 timed starts and 26 stock memory runs with 110 seconds under load. All nine 100-Pod functional starts also passed. All 43 plotted runs requested the VM resources above. Live affinity records survived for 19, with the controller on one socket and the worker spanning two. Use `830d9302` to read that series, including its 400-Pod runc/Python batch diagnostics. Use `155ea099` for subsequent startup bundles that still include memory snapshots.

At `026986ed` the rebuilt engines passed separate ten-Pod startup and memory checks. Additional memory checks covered embedded WAMR and Wasmer at 100 Pods and embedded Wasmer at 400. Keep this subset, the earlier series and any new series separate. The private Metrics Server investigation has ended. Bring concrete failures of the standard methods to the maintainer before proposing further instrumentation.

At ten Pods the crun/WAMR startup interval overlapped seven others. At 400, shim/WasmEdge reached the last Hello in 69.466–69.956 s and crun/WAMR in 75.379–75.866 s, reversing their published order.

At every density, both worker memory estimates for crun/WAMR were lower than for the other three embedded Wasm engines, as in the published data, and higher than for both Python controls, reversing the published order. Both estimates exceeded shim/WasmEdge at every density and fell below shim/Wasmer at 10 and 100 Pods. Relative to shim/Wasmtime, crun/WAMR was lower at 10 Pods and higher at 100 and 400.

The published figures label memory in MB. The current reader reports MiB. The guests used Linux 5.15.0-198-generic and Python 3.9.19 for the Python controls. The paper reports Linux 5.4. One run per point cannot establish a ranking or explain the differences.

The [archived Kubernetes collector](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/resource_manager/kubecontrol/cloud/resource_usage.py#L87-L110) restricted Pod readings to `kube-system` and stripped units. The [Linux collector](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/resource_manager/kubecontrol/cloud/resource_usage_os.py#L122-L156) kept used percentage and free memory. Historical normalization, timing and repetitions remain uncertain. The [historical CSV consistency checker](https://github.com/atlarge-research/continuum/blob/71d0f944d2f0cf2166a303b55548d7e30042c280/projects/wasm-memory/analysis.py) is archived. Both current figure readers select CLI results against the [same catalog](../../projects/wasm-memory/analysis.py).
