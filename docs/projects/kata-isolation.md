# R07 Kata isolation study

[Thesis and figure map](kube_kata_on_continuum.md#br23-thesis-reproduction) · [Case catalog](../../projects/kata-isolation/cases.json) · [Programs and YAML](../../projects/kata-isolation)

Compare runc/overlayfs, Kata-QEMU/overlayfs and Kata-Firecracker/devmapper on startup, memory and CPU. Two extra Kata-QEMU/devmapper startup cases help compare storage and hypervisors. The [development results](#development-comparison) below are separate from the published results. Use the same analysis commands for new measurements.

The catalog has 42 labels. Recover historical files with `git show 0fae5e52:<path>` using `archived_configuration.path`. The [capacity case](#capacity-observation) remains a documented limitation. The remaining 41 labels use 35 runs. Each four-worker startup pair and each one-worker CPU pair shares a run where the archived settings, effective inputs and methods coincide. The readers check these pairings. The four startup breakdowns reuse the same four strong two-worker runs.

## Prepare the inputs

From the checkout root, activate the [Python environment](../guides/developer_walkthrough.md). Under `~/.continuum/configs/profiles/software/` reuse the following profiles if already configured. Create only missing profiles.

- Copy [KubeControl](../../configs/profiles/software/kubecontrol.yaml) to `columbo-r03-local.yaml`. Set the six [R03 paths](columbo.md) for the node archive, manifest and four component OCI archives. Preserve the digests and `oci-archive:` prefixes.
- Copy [Kube Kata](../../configs/profiles/software/kube-kata.yaml) to `kata-r04-local.yaml`. Set the [Kata 3.1.3 archive path](kube_kata_on_continuum.md#canonical-maintained-software-inputs). Keep `pod`, worker caching and stock Metrics Server. Use the supplied [kubelet TLS exception](kube_kata_on_continuum.md#resource-metrics-for-r04) only in an isolated test cluster. The following recipe replaces the R04 node and image settings with R03 inputs. R07 needs neither the successor binaries nor a prior R04 run.

Prepare the cases offline in a private local directory. Replace the `mktemp` parent if your home is shared. Keep each experiment and its two profiles together. The recipe copies seven inputs unchanged and invokes the [startup](../../projects/kata-isolation/startup.py) and [CPU](../../projects/kata-isolation/cpu.py) generators for the others. It selects the cloud tier because the experiment cluster is named `cloud`.

```bash
umask 077
R07=$(mktemp -d "$HOME/kata-study.XXXXXXXX") || exit 1
mkdir "$R07/runs"
python3 - "$R07" <<'PY'
from pathlib import Path
import json
import shutil
import subprocess
import sys
import yaml

project = Path("projects/kata-isolation")
source = Path.home() / ".continuum/configs/profiles/software"
root = Path(sys.argv[1]) / "inputs"
root.mkdir(mode=0o700)
r03 = yaml.safe_load((source / "columbo-r03-local.yaml").read_bytes())
kube = r03["software"]["modules"][0]["config"]
for row in json.loads((project / "cases.json").read_bytes())["cases"]:
    study, name = row["pass"], row["id"]
    if study == "capacity" or (row.get("scale") == "weak" and
                               (study, row["workers"]) in {("start", 4), ("cpu", 1)}):
        continue
    folder = root / name
    folder.mkdir(mode=0o700)
    experiment = folder / (name + ".yaml")
    if (project / experiment.name).is_file():
        shutil.copyfile(project / experiment.name, experiment)
    else:
        script = "cpu.py" if study == "cpu" else "startup.py"
        subprocess.run([sys.executable, project / script, name, "--output-dir", folder], check=True)

    profile = yaml.safe_load((source / "kata-r04-local.yaml").read_bytes())
    module, = profile["software"]["modules"]
    module["assign_to"]["match"] = {"tier": "cloud"}
    cfg = module["config"]
    cfg["node_artifact"] = kube["node_artifact"]
    cfg["image_pins"].update(kube["image_pins"])
    cfg["runtime"] = row["runtime"]
    cfg["runtime_filesystem"] = row["runtime_filesystem"]
    if cfg["runtime"] == "runc":
        del cfg["kata_artifact"], cfg["image_pins"]["jaeger"]
    use = yaml.safe_load(experiment.read_bytes())["use"]
    with (folder / (use["software"] + ".yaml")).open("x") as output:
        yaml.safe_dump(profile, output, sort_keys=False)
PY
```

## Run one case

Select a directory under `$R07/inputs`. Keep the original names and experiment bytes. For example, on the selected QEMU owner use the following for strong startup on two workers.

```bash
case_id=r07-start-strong-runc-w2
case_dir="$R07/inputs/$case_id"
cp -n configs/profiles/environment/local-qemu-cpupin-delete-on-exit.yaml "$case_dir/kata-study-local.yaml"
```

Edit that environment for each [admitted run](../guides/smoke_runner_isolation.md). Use one local owner, a fresh empty `base_path`, exclusive guest and base addresses, a bridge, gateway and available registry port. Set `guest_release: "22.04"` and [the four tool paths](../guides/configuration_reference.md#configure-the-qemu-environment). Keep CPU pinning and teardown enabled and Netperf and emulation disabled. Reserve enough distinct physical cores and RAM for the controller and workers plus base and host overhead. Kata requires nested KVM. Keep directly comparable cases on the same host with matching software.

Record the [host topology](#physical-cpu-placement) before launch. Run from the checkout root and check workload cleanup, guest teardown and inventory before releasing the allocation.

```bash
cat /etc/machine-id > "$case_dir/host.txt"
LC_ALL=C lscpu -p=CPU,CORE,SOCKET,ONLINE >> "$case_dir/host.txt"
python3 continuum.py "$case_dir/$case_id.yaml" --output-dir "$R07/runs/$case_id"
```

Keep the entire invocation directory containing `result.json`, the profiles and the host records together privately. After teardown copy `<base_path>/.continuum/cpu_affinity.jsonl` into `$case_dir`. Preserve the original SHA-256 digests of both host files. Use a separate directory for failures and retries. The analysis commands below expect exactly one successful invocation per selected case, with failed attempts preserved outside the globs. Run the readers from the matching checkout with fresh output paths. Missing or held inputs leave the corresponding comparison incomplete.

## Physical CPU placement

Set `study` to `startup`, `memory` or `cpu`, and `HOST_SHA` and `AFFINITY_SHA` to the recorded hex digests. Both input files must be regular files of at most 1 MiB.

```bash
PYTHONPATH=. python3 projects/kata-isolation/placement.py "$study" "$R07/runs/$case_id"/* \
  --topology "$case_dir/host.txt" "$HOST_SHA" \
  --affinity "$case_dir/cpu_affinity.jsonl" "$AFFINITY_SHA" \
  --output-dir "$case_dir/placement"
```

Match [placement.json](../../projects/kata-isolation/placement.py) to the analysis by run ID and canonical result digest. The [two observations](../../modules/infrastructure/qemu/cpu_affinity.py) check the same singleton pin per vCPU, distinct online physical cores across guests, and period and quota of 100,000 µs. They cannot establish uninterrupted pinning, exclusive use, ancestor limits or teardown. Check host comparability separately, especially for CPU where the figure reader matches software.

## Startup comparison

Measure from submission until the first complete API list with all original Pods Running on the intended workers. The [archived poller](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/resource_manager/kubernetes/kubernetes.py) also counted Succeeded Pods. The [current timer](../../modules/benchmarks/kube_startup/timing.py) uses the owner monotonic clock and includes SSH and API overhead. Keep the last incomplete poll to show detection uncertainty.

Give the controller and each worker the same VM size. The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=33) uses 100 Pods total for strong scaling and 25 per worker for weak scaling.

| Scaling | Workers | Pinned vCPUs per VM | GiB per VM | Total Pods | Pods per worker | Sleep |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Strong | 1 | 8 | 64 | 100 | 100 | 180 s |
| Strong | 2 | 6 | 32 | 100 | 50 | 120 s |
| Strong and weak | 4 | 4 | 16 | 100 | 25 | 60 s |
| Weak | 2 | 4 | 16 | 50 | 25 | 60 s |
| Weak | 1 | 4 | 16 | 25 | 25 | 60 s |

| Strong one-worker startup input | Private software profile | Pinned image | Cache sleep |
| --- | --- | --- | ---: |
| [runc/overlayfs](../../projects/kata-isolation/r07-start-strong-runc-w1.yaml) | `kata-study-runc-local` | [redplanet00](../applications/empty.md) | 30 s |
| [Kata-QEMU/overlayfs](../../projects/kata-isolation/r07-start-strong-kata-qemu-overlayfs-w1.yaml) | `kata-study-kata-qemu-local` | [ansk/empty](../applications/empty_kata.md) | 10 s |
| [Kata-QEMU/devmapper](../../projects/kata-isolation/r07-start-strong-kata-qemu-devmapper-w1.yaml) | `kata-study-kata-qemu-devmapper-local` | [ansk/empty](../applications/empty_kata.md) | 10 s |
| [Firecracker/devmapper](../../projects/kata-isolation/r07-start-strong-kata-fc-devmapper-w1.yaml) | `kata-study-kata-fc-local` | [ansk/empty](../applications/empty_kata.md) | 10 s |

The original runc configuration used KubeControl. Here Kube Kata supplies its default runc handler. The [Jobs](../../modules/benchmarks/kube_startup/workload.py) retain different images and cache sleeps for runc and Kata. The pins identify recovered bytes. Historical tag contents remain uncertain. A warmup Pod runs on each worker before a ten-second settle. Each measured Pod requests 50m CPU and 500 MiB without limits. Images are pre-pulled and both Jobs use `Never`. The archive used `IfNotPresent` for warmup. Check warmup completion, measured Pod placement and runtime, and cleanup of both Jobs alongside `benchmark/startup.json`. The measured Job must remain active through the final checks.

### Two-worker capture

The [generator](../../projects/kata-isolation/startup.py) enables `phase_capture: true` only for the four strong two-worker cases. This uses the same population and timer with two extra SSH observers. Keep worker journal and application logs, raw traces and clock files in the invocation for the [breakdowns](#two-worker-startup-breakdowns).

### Startup results

Pass 17 directories to the [reader](../../projects/kata-isolation/startup_results.py). This includes both QEMU/devmapper controls. They stay outside the scaling plots.

```bash
PYTHONPATH=. python3 projects/kata-isolation/startup_results.py "$R07"/runs/r07-start-*/* --output-dir "$R07/startup"
```

Figures 5.1 and 5.6 plot observed duration and the polling interval. Figure 7.1 expresses strong Kata duration as a percentage of runc at the same worker count, using nanoseconds. Join `figures` to `runs` by run ID in `analysis.json`. VM sizing also changes across the strong series.

### Two-worker startup breakdowns

```bash
PYTHONPATH=. python3 projects/kata-isolation/phase_figures.py "$R07"/runs/r07-start-strong-*-w2/* --output-dir "$R07/breakdowns"
```

The [reader](../../projects/kata-isolation/phase_figures.py) maps Figures 5.2, 5.3, 5.4 and 5.5 to QEMU/overlayfs, Firecracker/devmapper, runc and QEMU/devmapper respectively. In `analysis.json` follow the figure’s run ID to `breakdown.workers`. Each plotted row follows one Pod UID across panels. Rank the 50 Pods on each worker by the start of the sync that launched the initial container, breaking ties by UID.

The [phase join](../../projects/kata-isolation/startup_phases.py) follows the successful sync and the initial container through kubelet markers `0500`, `0504`, `0505`, `0514`, `0517` and the first application log. It flags earlier syncs separately. The owner panel bounds elapsed time since submission, including earlier work. The worker panel shows differences between consecutive events. For Kata the third panel uses [T0–T4 differences](kube_kata_on_continuum.md#r04-startup-procedure) within the corresponding Jaeger trace. Missing or ambiguous phases block these figures.

## Memory comparison

Use one controller and one worker with eight pinned vCPUs and 64 GiB each. The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=36) specifies 100 replicas where the [archived inputs](https://github.com/atlarge-research/continuum/tree/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/3_resource_usage/a_memory) specify 50. The original launcher omitted CPU and memory requests despite the configuration values. Use the same [empty image](../applications/empty.md) without requests or limits on all three runtimes.

The [probe](../../modules/benchmarks/mem_usage/measurement.py) uses equal windows in place of the two historical single reads. After a 30-second warmup, sample before and under load, with a ten-second settle and eleven `MemFree` readings one second apart in each window. Require the same 100 Ready Pods across the loaded window. Review the background summaries in `benchmark/memory.json`. The signed estimate includes whole-worker effects.

### Memory results

```bash
PYTHONPATH=. python3 projects/kata-isolation/memory_results.py "$R07"/runs/r07-mem-*/* --output-dir "$R07/memory"
```

The [reader](../../projects/kata-isolation/memory_results.py) writes `table-5.1.csv` with mean baseline minus loaded `MemFree` in KiB, divided by 1,024 and by the observed Pod count. In `table-7.1.csv` the Kata percentages use the unrounded estimates divided by the positive matched runc estimate and multiplied by 100. The runc percentage stays blank. Both tables link to `analysis.json` by run ID.

## CPU comparison

For Figures 5.8, 5.9 and 7.2 use the [catalog’s CPU allocation](../../projects/kata-isolation/cases.json) on the controller and every worker. Give each VM two vCPUs pinned to distinct physical cores, full quota and 16 GiB. One, two and four workers therefore have two, four and eight worker cores. Keep the controller separate from these totals.

The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=37) specifies the workload and [physical pinning](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=40). Its figures do not identify per-VM allocations. Seventeen of the 18 selected CPU inputs request two cores per VM. Only [two-worker strong Kata-QEMU](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/3_resource_usage/b_cpu_micro/strong_scalability/strong_node_2_kata_qemu_overlayfs_workers_4.cfg) requests four, doubling the worker cores relative to runc and Firecracker at that point. The matched comparison uses two cores per VM for this case too. Keep the four-core run separate from the matched comparison.

## CPU pilot

For strong scaling use eight Pods total. For weak scaling use eight Pods per worker. The [template](../../projects/kata-isolation/r07-cpu-runc-w1-p8.yaml) pins the Linux/AMD64 image recovered from `ansk/empty:stress` for Figure 5.7. It runs `sh -c 'stress-ng --cpu 1 --timeout $TIMEOUT'` without resource requests or limits. The recovered Alpine package is stress-ng 0.14.00-r0. The historical tag may have changed.

The first layer matches the [Kata sleep image’s Alpine 3.18.4 layer](../applications/empty_kata.md). The [stress recipe](../../application/stress/src/Dockerfile) matches the command but leaves the package version unpinned. Use the template digest for the measurements. The Job overrides the image’s 30-second default.

The [procedure](../../modules/benchmarks/stress/runtime.py) pre-pulls on each worker, warms one Pod per worker for ten seconds and settles ten seconds after warmup cleanup. Time the 60-second workload from Job submission through observed completion of the Job and its Pods. Check that each worker received the same number of measured Pods. Read `cpu-samples.json` with `completed.json`. Pod and worker samples are discrete. Missing Pod values remain missing. The Linux worker counters include background work.

## CPU results

```bash
PYTHONPATH=. python3 projects/kata-isolation/cpu_results.py "$R07"/runs/r07-cpu-*/* --output-dir "$R07/cpu"
```

The [reader](../../projects/kata-isolation/cpu_results.py) uses 15 results for 18 labels. Figures 5.8 and 5.9 plot Job durations. Use `analysis.json` to match each label to a run ID. Subtract `poll_width_ns` from `observed_ns` to locate the start of the last incomplete poll. This interval measures detection uncertainty.

For Figure 7.2 pair Kata and runc weak-scaling durations at the same worker count, eight Pods per worker, and express Job duration as a percentage of runc. All six labels match this inference from the [published bars](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=48). The bars supply no raw Job observations.

## Development comparison

The 35 runs used several source revisions on MCS node2, a 20-core Xeon Silver 4210R host with Ubuntu 22.04. Guests ran Ubuntu 22.04.5, containerd 1.7.27 and the R03 Kubernetes 1.27 build. All 110 VMs matched the planned core placement at both observations. runc used `host-model`, Kata used `host-passthrough` with tracing and Jaeger. Only QEMU/devmapper used [sandbox-only cgroup accounting](kube_kata_on_continuum.md#br23-devmapper-startup-cases). Differences include configuration and observation costs. Each point comes from one run.

| Measure | Published comparison | Development observations |
| --- | --- | --- |
| [Startup](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=34) | Sublinear gains with a fixed Pod count | From one to four workers strong durations fell 44.1% for runc, 62.3% for QEMU and 58.6% for Firecracker. Weak durations rose 81.0%, 34.1% and 40.3% respectively. |
| [Memory](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=37) | 10, 152 and 135 MiB per Pod in the same order | 8.923, 138.993 and 134.931 MiB. Firecracker was 2.9% below QEMU here versus 11.2% from the rounded published values. |
| [CPU](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=38) | Kata strong durations 4–15% above runc, roughly constant weak durations | One-worker QEMU and Firecracker exceeded runc by 20.1% and 23.5%. Differences were 7.4–10.3% on two and four workers. Weak durations rose 0.8%, 14.4% and 12.6% for runc, QEMU and Firecracker. All 216 Pods completed, with only 2–4 distinct CPU observations each. |

The two-worker QEMU/devmapper control took 8.083 s longer than QEMU/overlayfs and 5.843 s longer than Firecracker/devmapper. The [published breakdowns](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=35) also put QEMU/devmapper last. The timing endpoints may differ and the individual effects of storage and hypervisor remain unresolved.

## Capacity observation

**1.0 limitation.** In four attempts with the [1,000-Pod case](../../projects/kata-isolation/r07-capacity-w1-p1000.yaml) on a 128-GiB Kata-QEMU/overlayfs worker, three system Pods occupied three of the worker’s 110 slots. At most 107 workload Pods reached Running with CRI confirmation. Each final poll showed 893 unassigned Pods with scheduler slot events. Sandbox setup warnings disqualified all four attempts. Workload cleanup failed on the first two. VM teardown succeeded in all four. Keep these results as evidence of the limitation. No timeout experiment is required.

### Check a moved capacity result

With the repository on the Python path, pass the directory containing `result.json` to the [reader](../../modules/benchmarks/kata_capacity/replay.py). Keep all referenced files with the result.

```python
from modules.benchmarks.kata_capacity.replay import replay

report = replay("/absolute/private/capacity-results/run-id")
if report["status"] == "held":
    raise ValueError(report["reason"])
for row in report["observations"]:
    print(row["running"], row["pending_unassigned"], row["background_slots"])
```

`stock_slots_verified` covers the observed slot limit only. Elapsed readings must fit the observation schedule. A copied result cannot independently establish command durations, cleanup deadlines, physical placement or host teardown. Keep the host checks with the run.
