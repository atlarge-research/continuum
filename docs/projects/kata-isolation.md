# R07 Kata isolation study

[Source and YAML](../../projects/kata-isolation) · [Study contract and figure map](kube_kata_on_continuum.md#br23-thesis-reproduction) · [Development results and holds](../development/rework_release_handoff.md#columbo-and-kata)

The [catalog](../../projects/kata-isolation/cases.json) selects 42 cases and pins 41 archived configurations. Recover each original using `git show 0fae5e52:<path>` with its `archived_configuration.path`. Six pairs with identical archived bytes stay distinct until effective inputs and protocols agree. The published memory target is 100 Pods per worker despite 50 in each archived input. Keep the independent [R04 startup](kube_kata_on_continuum.md#r04-startup-procedure) gate separate. Use the [startup figures](#startup-results), [memory tables](#memory-results) and [CPU figures](#cpu-results) for development comparisons. The [startup pilots](../rework_kickoff.md#r07-startup-pilots) cover both scaling series and the two separate devmapper controls. Check the [capacity evidence](../rework_kickoff.md#r07-capacity-pilots) separately. Scientific qualification remains open.

For each admitted case use one local QEMU owner, fresh exclusive addresses and workspace, pinned full-quota Jammy VMs, no emulation or netperf and deletion on exit. Complete the private [environment and software profiles](kube_kata_on_continuum.md#canonical-maintained-software-inputs) named by `use`. Follow [host admission](../guides/smoke_runner_isolation.md). The commands below illustrate individual cases with separate private results.

## Physical CPU placement

For each CPU, memory or startup run, keep a private snapshot from the admitted QEMU host. Copy the value of `/etc/machine-id` to line one of `host.txt`, then append the unmodified output of `LC_ALL=C lscpu -p=CPU,CORE,SOCKET,ONLINE` with its header. After teardown preserve `<base_path>/.continuum/cpu_affinity.jsonl` from the same fresh workspace. Record the SHA-256 digest of each file with the original evidence. Use regular files no larger than 1 MiB each. The result directory alone lacks these observations.

Run the [placement reader](../../projects/kata-isolation/placement.py) offline with `cpu`, `memory` or `startup`. Set `HOST_SHA` and `AFFINITY_SHA` to the recorded hex digests and choose a new output directory.

```bash
PYTHONPATH=. python3 projects/kata-isolation/placement.py startup /absolute/private/result \
  --topology /absolute/private/host.txt "$HOST_SHA" \
  --affinity /absolute/private/cpu_affinity.jsonl "$AFFINITY_SHA" \
  --output-dir /absolute/private/placement
```

Match `placement.json` to the analysis row by run ID and canonical result digest. The reader replays the case and checks both [native observations](../../modules/infrastructure/qemu/cpu_affinity.py) against the guest UUIDs, names, disks and requested core counts. At both checks, each vCPU must be pinned to the same logical CPU with a live period and quota of 100,000 µs. The controller and workers must use distinct online physical cores. Each pin lists a logical CPU in vCPU order with its socket and core in the same position in `socket_core`.

The machine ID ties the supplied topology to the reported host. It cannot date the snapshot or establish the boot or eligible CPU set. The observation intervals use host wall time. They cannot independently bracket monotonic workload timings or establish uninterrupted pinning, exclusive use, ancestor limits or VM teardown.

## Startup comparison

For [Figures 5.1 and 5.6](kube_kata_on_continuum.md#br23-thesis-reproduction) time workload submission through the first observation of all requested Pods Running. Keep the last incomplete poll and distinguish Running from Ready and successful exit. The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=33) uses 100 Pods in total for strong scaling and [25 per worker](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=36) for weak scaling. The archived [poller](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/resource_manager/kubernetes/kubernetes.py) counted Succeeded Pods alongside Running ones. Keep all original Pods alive through the observation and verify placement on every worker.

Use the private `kata-study-local` environment and the matching software profile for each worker count. The [runc application](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/application/empty/empty.py) and [Kata application](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/application/empty_kata/empty_kata.py) used different mutable tags and cache durations. Preserve those differences in the comparison. Recovery pins the current bytes of each image. Historical byte identity remains unproved.

| Strong one-worker startup input | Private software profile | Pinned image | Cache sleep |
| --- | --- | --- | ---: |
| [runc/overlayfs](../../projects/kata-isolation/r07-start-strong-runc-w1.yaml) | `kata-study-runc-local` | [redplanet00](../applications/empty.md) | 30 s |
| [Kata-QEMU/overlayfs](../../projects/kata-isolation/r07-start-strong-kata-qemu-overlayfs-w1.yaml) | `kata-study-kata-qemu-local` | [ansk/empty](../applications/empty_kata.md) | 10 s |
| [Kata-QEMU/devmapper](../../projects/kata-isolation/r07-start-strong-kata-qemu-devmapper-w1.yaml) | `kata-study-kata-qemu-devmapper-local` | [ansk/empty](../applications/empty_kata.md) | 10 s |
| [Firecracker/devmapper](../../projects/kata-isolation/r07-start-strong-kata-fc-devmapper-w1.yaml) | `kata-study-kata-fc-local` | [ansk/empty](../applications/empty_kata.md) | 10 s |

The [runc archive](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/strong_scalability/node_1_runc.cfg) selected KubeControl and left the filesystem implicit. Use Kube Kata’s default runc handler on overlayfs. The [QEMU/overlayfs input](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/strong_scalability/node_1_kata_qemu_overlayfs.cfg) selected overlayfs explicitly. The [Firecracker input](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/strong_scalability/node_1_kata_fc.cfg) used the [devmapper default](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/resource_manager/kube_kata/kube_kata.py).

Use the linked YAML for strong scaling on one worker. For the other inputs select a startup ID from the [catalog](../../projects/kata-isolation/cases.json) and run the [generator](../../projects/kata-isolation/startup.py) once in a private directory. It preserves the image and profiles for that runtime. Supply both profiles beside the experiment or in the profile search path. The QEMU/devmapper comparison covers only [strong scaling](https://github.com/atlarge-research/continuum/tree/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/strong_scalability) on one and two workers.

Give the controller and every worker the same VM size. The [weak inputs](https://github.com/atlarge-research/continuum/tree/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/weak_scalability) and four-worker strong inputs coincide in size and load. Keep their case IDs distinct.

| Scaling | Workers | Pinned vCPUs per VM | GiB per VM | Total Pods | Pods per worker | Sleep |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Strong | 1 | 8 | 64 | 100 | 100 | 180 s |
| Strong | 2 | 6 | 32 | 100 | 50 | 120 s |
| Strong and weak | 4 | 4 | 16 | 100 | 25 | 60 s |
| Weak | 2 | 4 | 16 | 50 | 25 | 60 s |
| Weak | 1 | 4 | 16 | 25 | 25 | 60 s |

```sh
python3 projects/kata-isolation/startup.py r07-start-weak-runc-w1 --output-dir /absolute/private/inputs
python3 continuum.py /absolute/private/inputs/r07-start-weak-runc-w1.yaml --output-dir /absolute/private/weak-results
```

The [startup Jobs](../../modules/benchmarks/kube_startup/workload.py) preserve the requests in the [runc launcher](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/application/empty/launch_benchmark_kubecontrol_pod.yml) and [Kata launcher](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/application/empty_kata/launch_benchmark_kube_kata_pod.yml) without limits. Use one cache Job with one Pod per worker, each requesting half the worker CPUs and 500 MiB. Verify completion and removal on every worker, then settle for ten seconds. Submit one measured Job with 50m CPU and 500 MiB per Pod. Let the scheduler spread both Jobs over the assigned worker hostnames. [Admission](../../modules/benchmarks/kube_headroom.py) checks room for the larger demand in each resource, including two CPUs for the weak cache even though its measured Job requests only 1.25. Pre-pull by digest and use `Never` for both Jobs. The archive used `IfNotPresent` for the cache. Set completions equal to parallelism and use `backoffLimit: 0` for the Job. The kubelet can still retry sandbox creation for the same Pod. The archive omitted completions.

Check the Burstable cgroup, CPU shares and memory-based OOM score against both CRI and containerd. The sandbox annotations carry the Pod shares while the pause task has two shares. The [cache check](../../modules/benchmarks/kube_sleep_cache.py) requires a successful exit and both Start and End lines. For Kata also require the final `(alpine:3.18.4)` line. Check sleep duration through End. Verify the same runtime configuration across both Jobs. For devmapper check the same owned pool and its counters on each read. Require distinct active thin devices for both snapshots of every Pod within each Job on the same worker.

For [QEMU/devmapper](kube_kata_on_continuum.md#br23-devmapper-startup-cases) set `runtime_filesystem: devmapper` in both the benchmark and software module. Without the benchmark setting QEMU requires overlayfs. The [worker probe](../../modules/benchmarks/empty_kata/cgroups.py) runs after the timed observation. It reads all QEMU tasks before and after each sandbox scope check. Match the VMM and parent shim to the native process records, the delegated systemd scope to the Pod and sandbox IDs, and every observed thread to that scope. These samples cannot establish continuous membership. The accounting policy differs from the other cases.

The [timer](../../modules/benchmarks/kube_startup/timing.py) uses `CLOCK_MONOTONIC` on the Continuum owner. The archive used controller timestamps and polled without a fixed pause. Here `owner-clock.json` brackets the create and each complete Pod list, including continuation pages. Elapsed time includes SSH and API overhead. Wait half a second between incomplete observations and stop after 180 polls or 180 seconds, whichever comes first.

The first full Running list must contain all original Pods with their initial application containers in the required distribution across workers. A missing Pod after its first appearance, a replacement or a lost assignment invalidates the run. Subtract `poll_width_ns` from `observed_ns` to locate the start of the last incomplete poll relative to submission. Use zero if the first poll was complete. This interval bounds API observation uncertainty. It cannot identify the exact instant of the last container start. For a one-worker strong run, select one input from the table and a fresh output directory after host admission.

```sh
python3 continuum.py projects/kata-isolation/r07-start-strong-runc-w1.yaml --output-dir /absolute/private/startup-results
```

The [procedure](../../modules/benchmarks/kube_startup/runtime.py) allows 30 seconds for the same Pods and their Job to report Ready after the timed observation. The 180-second verification budget starts after the timed observation and covers readiness and all workers together. Keep the same initial applications Running with unchanged start times through every check. Compare their Ready objects, assignments and all native pairs before and after the task checks. Match each Pod UID to the same worker in the API and CRI inventories. Verify the boot, process identities, runtime and effective resource settings on that worker.

After the first full API and CRI checks, Continuum [checks the active tasks](../../modules/benchmarks/mem_usage/bindings.py) concurrently across workers. Each worker runs its own commands in order. All readers finish before the next Node check or cleanup. In `commands.jsonl`, receipt numbers follow reservation order and rows follow completion order. Use the receipt name to find the streams. [Replay](../../modules/benchmarks/kube_kata_inputs.py) permits different completion orders across workers only during these checks.

For runc startup and memory, check `runc_tasks_per_read` in `protocol.json`. The [worker](../../modules/benchmarks/mem_usage/bindings.py) reads up to ten application and pause pairs in CRI order per command after timing or sampling. Match each process to its CRI PID, executable, command and full cgroup path including the Pod UID and QoS class. Verify the same start ticks at the end of the group. A failed read blocks acceptance. Check the remaining recorded generations even after a failure. Earlier single-worker results omit the field and replay one process per command.

Read `benchmark/startup.json` alongside `owner-clock.json`, the raw command replies and the cleanup records. For multiple workers match `worker_boot_ids` against the per-worker entries in `worker-capacity.json` and `process-cleanup.json`. Check both foreground Job deletions by UID. For every measured Pod verify removal of both runc tasks and the shim, or of the Kata VMM and its shim. A successful measurement can survive a cleanup failure in the result. Require successful workload cleanup, VM teardown and overall acceptance before using it. All seven [one-worker development pilots](../rework_kickoff.md#r07-startup-pilots) passed, including the three generated 25-Pod cases. Check the subsequent Job reads separately. The first Job read lagged the timed Pod list in all three 25-Pod cases and in the 100-Pod QEMU/overlayfs and Firecracker cases. Differences in images, warmups, tracing and accounting limit comparisons.

### Two-worker capture

The generator enables `phase_capture: true` only for the four strong two-worker cases. This optional [capture](../../modules/benchmarks/kube_startup/phase_capture.py) uses the same population and timer. It adds two foreground SSH observers during startup, so allow for their overhead. Start with a retained journal cursor and the running kubelet identity on each worker. Keep the two `clock-node-<vm_id>.json` files. They bind each Node UID and boot to the same owner boot and bracket worker wall times with `CLOCK_MONOTONIC_RAW` requests and replies. In `startup.json`, `phase_clocks.origin` brackets the owner’s monotonic submission reading. The last clock sample follows the active task checks.

After those checks, read each initial `empty/0.log` in batches of at most 16 while the Pods are active. Recover the original cursor, then require journal entries from the same worker boot and kubelet process. Check the active population again. After successful cleanup, Kata runs have up to 120 seconds to collect traces from both workers. Search by container and sandbox identity and retain the exact raw traces. Each nonempty reply must contain a single trace with one `CreateContainer` span. A capture failure blocks acceptance even when cleanup succeeds. Replay checks these native inputs. For each Pod check the stage identities and timing bounds with the [project reader](#two-worker-startup-breakdowns).

### Check a moved startup result

Keep the directory containing `result.json` intact. From a matching checkout call [`replay(directory)`](../../modules/benchmarks/kube_startup/replay.py) offline. Use `measurement` only with `startup_observation_verified`. A `held` result supplies no measurement. The [memory reader’s limits](#check-a-moved-memory-result) apply, with one exception for [two-worker capture](#two-worker-capture). Each journal read from the saved cursor and each trace batch can return up to 32 MiB on stdout. A decoded trace response must fit in 1 MiB. The total stays at 192 MiB.

Replay checks the lock and staged references, both Jobs and the full sequence of native replies. It reconstructs the command range of every timed interval from the create and paged lists, checks the recorded monotonic values and regenerates all nine procedure documents and both summary fields for elapsed time and poll width. It also checks the active tasks and their removal. The result cannot independently authenticate the owner clock or establish durations outside the timed interval. Check physical placement, VM identities and teardown separately.

### Startup results

Run the [startup reader](../../projects/kata-isolation/startup_results.py) offline with 17 complete result directories in any order. In this example `startup-results` contains only those directories.

```sh
PYTHONPATH=. python3 projects/kata-isolation/startup_results.py /absolute/private/startup-results/* --output-dir /absolute/private/startup-figures
```

For each main runtime supply both scaling cases at one and two workers and either case at four workers. Supply both strong QEMU/devmapper cases separately. The reader matches the experiment bytes, rebuilds each lock and replays the [measured procedure](#check-a-moved-startup-result). Each four-worker pair must have matching archive pins and identical generated settings apart from the benchmark ID. Both labels then reference one verified run. Use the same [profile layout and software versions](#memory-results) across the set. Require one reported host, 17 separate workspaces and 50 distinct VM, Node and boot identities including the controllers.

Figures 5.1 and 5.6 plot elapsed seconds and the polling interval for strong and weak scaling. Figure 7.1 divides each strong Kata duration by the strong runc duration at the same worker count, using nanoseconds before converting to percent. Join `figures` to `runs` in `analysis.json` by run ID for the source observations. The two `qemu_devmapper_controls` stay outside these series. The plots cannot isolate runtime or storage effects. Check physical placement and teardown separately. Check the [two-worker startup breakdowns](#two-worker-startup-breakdowns) separately.

### Two-worker startup breakdowns

For [Figures 5.2–5.5](kube_kata_on_continuum.md#br23-thesis-reproduction) use the same four strong two-worker results as in the [startup analysis](#startup-results), including the QEMU/devmapper control. In this example the input directory contains only those four result directories. Use a new private output directory.

```sh
PYTHONPATH=. python3 projects/kata-isolation/phase_figures.py /absolute/private/two-worker-results/* --output-dir /absolute/private/breakdowns
```

The [reader](../../projects/kata-isolation/phase_figures.py) maps Figures 5.2, 5.3, 5.4 and 5.5 to QEMU/overlayfs, Firecracker/devmapper, runc and QEMU/devmapper respectively. In `analysis.json` follow the figure’s run ID to `breakdown.workers`. Each plotted row follows one Pod UID across panels. Rank the 50 Pods on each worker by the start of the sync that launched the initial container, breaking ties by UID.

The [phase join](../../projects/kata-isolation/startup_phases.py) checks the pinned kubelet and the successful sync for each initial container and sandbox. Match the [archived markers](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/application/empty_kata/empty_kata.py) `0500`, `0504`, `0505`, `0514` and `0517` in journal order and time. Line one follows the saved cursor. The application timestamp comes from the initial CRI stdout record. Missing or ambiguous stages block the figure set.

In each Pod’s `deployment`, `earlier_sync_lines` lists preceding typed `0500` records in journal order for the same namespace, name and UID. Each plot counts Pods with at least one such record. An earlier sync by itself does not establish a failure or its cause. A sandbox creation failure can precede a successful CRI attempt zero.

The owner panel shows elapsed bounds from submission to the successful sync start and to the application log. These elapsed times include any earlier work after submission. Subtract the latest possible origin from the earliest event time for the lower bound and the earliest origin from the latest event time for the upper bound. The worker panel uses consecutive differences in local nanoseconds. Pod setup ends at `0504`, just before directory creation. Directories and volumes run to `0505`, sandbox setup to `0514`, container creation to `0517` and the last interval to the first application log. These intervals include all work between the markers.

For Kata, read the [T0–T4 operands](kube_kata_on_continuum.md#r04-startup-procedure) in microseconds on the raw trace containing the current container and sandbox. Check that all candidates for these operations share the anchor’s root and Jaeger process, including both `StartVM` spans and both `ttrpc.StartContainer` spans. The third panel uses trace differences alone. No worker clock alignment is needed for those differences. Verify placement and teardown separately.

## Memory comparison

Use one controller and one worker with eight pinned vCPUs, full quota and 64 GiB each. The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=36) uses 100 replicas. All three [archived inputs](https://github.com/atlarge-research/continuum/tree/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/3_resource_usage/a_memory) specify 50. At `0fae5e52` the [memory launcher](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/application/mem_usage/launch_benchmark_kubecontrol_pod.yml) left both request fields commented out. Keep requests and limits absent even though the configurations specify 0.05 CPU and 0.5 GB. The archived validator required KubeControl even for inputs selecting Kata. Treat these configurations as historical settings without assuming that they ran unchanged.

Match runc/overlayfs, Kata-QEMU/overlayfs and Firecracker/devmapper on the maintained [Kube Kata profiles](kube_kata_on_continuum.md#canonical-maintained-software-inputs) with stock Metrics Server. The [archived memory procedure](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/application/mem_usage/mem_usage.py) used the empty application. Use the same [recovered shell image](../applications/empty.md) in each arm. Pre-pull by digest and use `Never` for both Jobs. The archive used `IfNotPresent` for the one-Pod, 30-second warmup. Verify completion and removal before the baseline. Use a single 100-Pod Job with `SLEEP_TIME=6000` for the loaded window and delete it by UID after measurement.

The [worker probe](../../modules/benchmarks/mem_usage/measurement.py) adds equal settling and sampling windows to the two archived single reads. In each window wait ten seconds, then read `/proc/meminfo` eleven times at one-second intervals. Require every read to start at or after its target and finish within 250 ms on the same worker monotonic clock. Preserve the raw readings. Check the same 100 owned Pods remain Ready throughout the loaded window and report background differences separately. The probe alone cannot establish membership.

For Table 5.1 subtract mean loaded `MemFree` from mean baseline `MemFree` in KiB and divide by 1,024 and by the observed Pod count. Keep the signed estimate in MiB per Pod, including worker and runtime effects. Use 100 times the unrounded estimate divided by the positive matched runc estimate for [Table 7.1](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=47). All three [development pilots](../rework_kickoff.md#r07-memory-pilots) passed on one worker. Each estimate comes from one run.

Use the private `kata-study-local` environment for all three inputs. Keep each runtime in its own fresh allocation. Record the observed CPU model, tracing and collector settings alongside the estimates.

| CLI input | Private software profile | Storage |
| --- | --- | --- |
| [runc](../../projects/kata-isolation/r07-mem-runc-w1-p100.yaml) | `kata-study-runc-local` | overlayfs |
| [Kata-QEMU](../../projects/kata-isolation/r07-mem-kata-qemu-overlayfs-w1-p100.yaml) | `kata-study-kata-qemu-local` | overlayfs |
| [Firecracker](../../projects/kata-isolation/r07-mem-kata-fc-devmapper-w1-p100.yaml) | `kata-study-kata-fc-local` | devmapper |

The [procedure](../../modules/benchmarks/mem_usage/runtime.py) checks for 100 free slots and IPv4 addresses and reserves headroom for 5 CPUs and 50,000 MiB in the admission calculation alone. It includes existing Pod requests, init peaks and overhead. Keep the stock 110 slots and omit the private capture options. After admission, run the selected input with a fresh private output directory.

```sh
python3 continuum.py projects/kata-isolation/r07-mem-runc-w1-p100.yaml --output-dir /absolute/private/memory-results
```

Allow up to 300 seconds for all 100 Ready Pods. Check `benchmark/memory.json` for the worker boot, signed estimate, readings, Pod UID to container and sandbox pairs, and background snapshots. The procedure compares each owned Pod’s full API object, including its resource version, between the selected and worker-wide reads and across the loaded window. The unchanged objects establish API-level readiness within that bracket. They cannot detect an interruption hidden from Kubernetes. Check the subsequent native task and shim observations in `commands.jsonl` and both UID-scoped deletions. For runc use the same [grouped reads](#startup-comparison) as startup.

For Kata, check the unchanged RuntimeClass, hypervisor configuration and software module’s Jaeger collector on the worker. A single containerd task list ties all 100 application and sandbox pairs to their VMMs. The [native checks](../../modules/benchmarks/mem_usage/bindings.py) match KVM descriptors and parent shims. Firecracker additionally needs 200 distinct active snapshots on the worker’s owned thin pool. The estimate includes the effects of the installed runtime and services.

The Job and Pod lists can empty while containerd still retains stopped containers and sandboxes. Check `warmup-cleanup.json` and `cleanup.json` against the final CRI inventories for each Job. Check `process-cleanup.json` for the absence of 300 recorded process generations for runc or 200 for Kata. Confirm VM teardown separately. Treat missing evidence or a failed cleanup as a hold.

### Check a moved memory result

Keep the directory containing `result.json` intact. From a matching checkout run [`replay(directory)`](../../modules/benchmarks/mem_usage/replay.py) offline. The reader needs no guests, original profiles or release archive. It rechecks the resolved plan, guest addresses, image references, warmup and both observations against the original commands. It compares all eight regenerated documents, both Jobs’ cleanup and the result summary. The reader accepts up to 4,096 commands and 192 MiB of benchmark evidence. The manifest and each artifact except `commands.jsonl` must fit in 2 MiB.

Use `measurement` only for `worker_memory_verified`. A `held` result supplies no estimate. The reader checks the Nodes’ reported identities and the sample times on the worker. The command log cannot establish SSH durations or owner deadlines. Verify physical pinning, guest UUIDs and VM teardown against the host evidence separately. Report hardware and workload differences when comparing results.

### Memory results

Run the [memory reader](../../projects/kata-isolation/memory_results.py) offline with one complete result directory per runtime in any order. Choose a new output directory outside the inputs.

```sh
PYTHONPATH=. python3 projects/kata-isolation/memory_results.py \
    /absolute/private/runc /absolute/private/qemu /absolute/private/firecracker \
    --output-dir /absolute/private/memory-tables
```

The reader replays all three runs, matches the tracked experiment bytes and rebuilds the locks with the recorded settings. Keep the original profile names in the lock, both beside the experiment or both under the same `~/.continuum/configs/profiles/` tree. Use matching guest versions, common software inputs, Kata release and collector pins. The invocations must report one host and distinct workspaces. All six guests must have distinct VM, Node and boot identities.

Use `table-5.1.csv` for signed MiB per Ready Pod and `table-7.1.csv` for the same estimates with percentages of runc. The runc percentage stays blank. Both tables link to `runs` in `analysis.json` by run ID. Check both sets of readings, their signed sum difference in KiB and all four background snapshots there. Compare the source revisions, private profiles, physical CPU modes, tracing and collector settings against the separate host records before interpreting differences. The reported host identifier alone cannot prove placement.

## CPU comparison

For Figures 5.8, 5.9 and 7.2 use the [catalog’s CPU allocation](../../projects/kata-isolation/cases.json) on the controller and every worker. Give each VM two vCPUs pinned to distinct physical cores, full quota and 16 GiB. One, two and four workers therefore have two, four and eight worker cores. Keep the controller separate from these totals.

The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=37) specifies the workload and [physical pinning](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=40). Its figures do not identify per-VM allocations. Seventeen of the 18 selected CPU inputs request two cores per VM. Only [two-worker strong Kata-QEMU](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/3_resource_usage/b_cpu_micro/strong_scalability/strong_node_2_kata_qemu_overlayfs_workers_4.cfg) requests four, doubling the worker cores relative to runc and Firecracker at that point. The matched comparison uses two cores per VM for this case too. Keep the four-core run separate from the matched comparison.

To check sensitivity to the archived allocation, generate the separate input below. It gives the controller and both workers four vCPUs each and keeps four measured Pods per worker. Follow the [pilot procedure](#cpu-pilot) with the generated `-archive-cores.yaml` file. Keep its result outside the [matched set](#cpu-results). The reader rejects it even if the filename in the lock is changed.

```sh
python3 projects/kata-isolation/cpu.py r07-cpu-strong-kata-qemu-overlayfs-w2 --archive-cores --output-dir /absolute/private/inputs
```

## CPU pilot

The [project generator](../../projects/kata-isolation/cpu.py) takes one `r07-cpu-{strong,weak}-{runc,kata-qemu-overlayfs,kata-fc-devmapper}-w{1,2,4}` ID. It uses the [one-worker input](../../projects/kata-isolation/r07-cpu-runc-w1-p8.yaml) for the common image and VM allocation. Strong scaling splits eight Pods equally. Weak scaling uses eight per worker. Within each runtime the two one-worker IDs produce equivalent inputs. Preserve the case ID and run ID for each result.

Place `kata-study-local.yaml` and the selected [software profile](kube_kata_on_continuum.md#canonical-maintained-software-inputs) in the private input directory. Use Kubernetes v1.27.0, Pod deployment, worker caching and stock resource metrics. Omit Pod capacity overrides and private witnesses. Both Kata runtimes require nested KVM, the pinned archive and Jaeger.

| Software profile | `runtime` | `runtime_filesystem` |
| --- | --- | --- |
| `kata-study-runc-local.yaml` | `runc` | `overlayfs` |
| `kata-study-kata-qemu-local.yaml` | `kata-qemu` | `overlayfs` |
| `kata-study-kata-fc-local.yaml` | `kata-fc` | `devmapper` |

Generate a fresh case there. The generator refuses to overwrite an existing file. Run the second command only after host admission.

```sh
python3 projects/kata-isolation/cpu.py r07-cpu-strong-runc-w2 --output-dir /absolute/private/inputs
python3 continuum.py /absolute/private/inputs/r07-cpu-strong-runc-w2.yaml --output-dir /absolute/private/cpu-results
```

The YAML pins the Linux/AMD64 leaf and config recovered from `ansk/empty:stress` on 2026-11-23. The preserved acquisition receipt SHA-256 is `6715b78ffc33e09042618319a28156703d39848c23596758fb51582ce2ccc734`. Verify both compressed layers, ordered DiffIDs and Alpine 3.18.4 package database for stress-ng 0.14.00-r0, GPL-2.0-or-later. Recovery from the public tag leaves historical byte identity unproved.

- Keep the baked `sh -c 'stress-ng --cpu 1 --timeout $TIMEOUT'` with no requests or limits. Pre-pull on every worker, then create a separate warmup Job with one Pod per worker and `TIMEOUT=10`. Verify the image, Pod, CRI, containerd and selected runtime bindings. Remove the warmup Job and verify cleanup before the ten-second settle. Count warmup against overall budgets but exclude it from measurements.
- Create one measured Job with `TIMEOUT=60s`, parallelism and completions equal to the Pod count and `backoffLimit: 0`. Require worker affinity, a hostname spread constraint for multiple workers and equal final counts. Reject any Pod that changes worker. The historical workqueue omitted completions. Time submission through observed completion of the Job and its Pods on the Continuum owner. Retain the last incomplete poll to bound detection uncertainty.
- Check the [workload evidence](../../modules/benchmarks/stress/workload.py) for both phases. The pinned image sets `TIMEOUT=30s`. CRI must supply one phase override and the OCI environment must preserve that order. Match the CRI and containerd specifications, sandbox, runtime, snapshots, image and recorded BestEffort settings. Retain the initial CRI log. Require complete stderr records from PID 1 for the requested duration, dispatch of one CPU stressor and successful completion. The reported duration checks the workload only. Use the owner clock for elapsed time.
- With runc, check the pinned `/usr/bin/stress-ng` binary and phase-specific command at PID 1. With [Kata](../../modules/benchmarks/stress/kata.py), verify the RuntimeClass UID and handler, both snapshots, the active containerd route and the software-owned Jaeger collector on each worker. Match the live CRI and containerd tasks to the pinned VMM, KVM and its parent shim. Each worker groups up to eight newly Running Pods per poll. Check the batch response, one task list and one ordered process read. Match the configuration digest across batches and route checks. The inner PID comes only from the workload log.
- Check [six native commands per Pod](../../modules/benchmarks/empty_kata/trace.py) for Kata-QEMU on overlayfs. For [Firecracker](../../modules/benchmarks/empty_kata/devmapper.py), check three pool reads per batch and fourteen commands per Pod. Only the Firecracker handler uses devmapper. Match the pool receipt, backing files, loops, table and device number across both Jobs. For the sandbox and application, join the printed ext4 source to its thin mapping and block number. Never execute the printed mount. Compare `snapshots` in each `binding-<uid>.json` with the worker pool in `runtime-proof.json`. Within one Job on one worker, each source, thin ID and block number must be unique.
- For each phase, verify the Job and Pods are gone. On every worker reconcile known and late sandboxes and check `crictl ps -a` for remaining containers, including exited ones. Retain late sandbox IDs across cleanup retries. Check the observed application or VMM and shim generations by PID and start ticks on the same worker boot. Delete only by confirmed Job UID.

Account for different [QEMU CPU modes](../../infrastructure/qemu/generate.py) (`host-model` for runc, `host-passthrough` for Kata), Kata tracing, Jaeger and different observation costs before interpreting any comparison. The [stress procedure](../../modules/benchmarks/stress/runtime.py) times submission through observed completion and collects discrete samples. Report the observed samples and gaps.

Run [`replay(directory)`](../../modules/benchmarks/stress/replay.py) from a matching checkout with the directory containing `result.json`. Keep the whole directory together. The reader checks each guest’s identity and the versions it reports across four Node lists from the two Jobs. These reports do not establish binary identity. Replay needs neither guest access nor the original Kata archive. Firecracker checks the recorded pool helper against [the local source](../../roles/resource_manager/kata_containers/files/devmapper.py). Treat `held` as unavailable. `discrete_samples_verified` covers the recorded Jobs, placements, runtime bindings, CPU observations and workload cleanup. It does not establish continuous coverage, the physical allocation or VM teardown independently. Check those against the host evidence.

Use `runtime-proof.json` to match each Pod UID to its node. Join command streams to `commands.jsonl` by `receipt` and check `vm_id`. Neither command numbers nor file order establish launch order across workers. An interrupted capture records `capture_failed: true`, a null return code and any partial streams.

Read `cpu-samples.json` with `completed.json` for each [stress case](../development/reproduction_inventory.md#cpu-stress-benchmark). Each accepted sample must include all workers in a single NodeMetrics response. At baseline, during the Job and at completion, retry a list missing any worker at one-second intervals. The NodeMetrics read has one deadline of 20 seconds or the remaining run budget, whichever is shorter. Preserve every attempt and use only a complete response. Duplicate names, invalid lists and command failures stop the run. Retries during the Job can delay the next poll and widen the completion interval. Keep repeated values, missing Pods and gaps visible. The [`worker_cpu`](../../modules/benchmarks/stress/cpu.py) records, keyed by node name, give the aggregate and per-vCPU [Linux counters](https://docs.kernel.org/filesystems/proc.html) in `/proc/stat` order, their tick rate and the raw command receipt. They include other activity on the worker, including measurement overhead.

CPU windows can arrive in milliseconds, for example `943ms`. Keep each raw value. The [duration parser](../../modules/benchmarks/analysis.py) requires a positive whole number of nanoseconds and the CPU reader caps the window at 300 seconds. For each gap, `reported_gap_ns` gives the exact difference between the current window start and the preceding reported end. `after` and `before` are approximate seconds and may round to the same value. With second-resolution timestamps, a 943 ms window ending one second after the preceding timestamp leaves an apparent 57 ms gap. The actual interval between scrapes remains uncertain.

Two PodMetrics responses can report the same whole second with different windows. [Metrics Server 0.7.2](https://github.com/kubernetes-sigs/metrics-server/blob/v0.7.2/pkg/storage/pod.go#L113-L123) uses the container start for fresh windows of at least 10 seconds and less than the configured 15 seconds. The reader accepts a change only for the same bound Pod and container when both windows fit that model. It uses the CRI `createdAt` value with the [kubelet](https://github.com/kubernetes/kubernetes/blob/v1.27.0/pkg/kubelet/metrics/collectors/resource_metrics.go#L151-L157) and [Metrics Server](https://github.com/kubernetes-sigs/metrics-server/blob/v0.7.2/pkg/scraper/client/resource/decode.go#L148-L156) conversions. Both inferred endpoints must align to milliseconds within the reported second. Cumulative CPU must stay nondecreasing and fit the configured vCPU count, allowing for [rate truncation](https://github.com/kubernetes-sigs/metrics-server/blob/v0.7.2/pkg/storage/types.go#L52-L60) and millisecond precision. The later record retains `same_second_window_delta_ns`. This is a window difference. The API does not independently establish subsecond timing.

Read workers in order after the baseline API queries and before submission. Read them again after observed completion and before log collection and the final API queries. In `timing.worker_bounds` each node’s `baseline_lead_ns_max` and `terminal_lag_ns_max` bound the extra time at either end in owner nanoseconds. Compare clocks only within a machine. The counters cover the whole worker and cannot attribute CPU time to individual Pods.

## CPU results

Run the [CPU reader](../../projects/kata-isolation/cpu_results.py) offline from the repository root with 15 complete result directories in any order. In this example `cpu-results` contains only those directories.

```sh
PYTHONPATH=. python3 projects/kata-isolation/cpu_results.py /absolute/private/cpu-results/* --output-dir /absolute/private/cpu-figures
```

Choose a new directory outside the results with an existing parent. Keep `analysis.json` alongside `figure-5.8.pdf`, `figure-5.9.pdf` and `figure-7.2.pdf` so every point retains its inputs and units.

For each runtime, supply either one-worker label and both scaling cases at two and four workers. Each directory must contain `result.json` and its saved artifacts. Keep the original experiment and profile names in the lock. The study checks the generated experiment bytes against the recorded digest, resolves the settings again and compares the lock bytes, common software inputs and guest versions. A missing case, duplicate run, changed experiment, inconsistent software pins or failed replay stops the comparison. The Nodes must report Ubuntu 22.04 LTS, containerd 1.7.27 and Kubernetes v1.27.0, including compatible build suffixes. Verify the original private profiles, physical placement and VM teardown separately.

Use `figures` to look up each label’s run ID in `runs`. The two one-worker labels share a run only after their generated bytes match. Each duration spans submission through observed completion. Subtract `poll_width_ns` from `observed_ns` to locate the start of the last incomplete poll. Keep these bounds separate from statistical uncertainty. The in-Job sample and worker read intervals include time spent waiting for responses. Their effect on the workload is unknown.

For Figure 7.2 pair Kata and runc weak-scaling durations at the same worker count, eight Pods per worker, and express Job duration as a percentage of runc. All six labels match this inference from the [published bars](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=48). The bars supply no raw Job observations.

## Devmapper pilots

The [QEMU](../../projects/kata-isolation/kata-qemu-devmapper-one.yaml) and [Firecracker](../../projects/kata-isolation/kata-fc-devmapper-one.yaml) inputs use the R04 VM shape and pinned sleep image with one measured Pod. Select `kata-r04-local` and `kata-qemu-devmapper-local` or `kata-fc-devmapper-local`. Verify the [guest pool, reboot and cgroup rules](kube_kata_on_continuum.md#br23-devmapper-startup-cases), actual snapshotter, VMM and trace identities and owned cleanup. A singleton cannot establish scaling behavior.

```sh
python3 continuum.py projects/kata-isolation/kata-qemu-devmapper-one.yaml --output-dir /absolute/private/qemu-results
python3 continuum.py projects/kata-isolation/kata-fc-devmapper-one.yaml --output-dir /absolute/private/fc-results
```

## Capacity observation

**1.0 limitation.** In [four attempts](../rework_kickoff.md#r07-capacity-pilots), three system Pods occupied three of the worker’s 110 slots. At most 107 workload Pods reached Running with CRI confirmation. Each final poll showed 893 unassigned Pods with scheduler slot events. Sandbox setup warnings disqualified all four attempts. Workload cleanup failed on the first two. VM teardown succeeded in all four. Keep these results as evidence of the limitation. No timeout experiment is required.

[`r07-capacity-w1-p1000`](../../projects/kata-isolation/r07-capacity-w1-p1000.yaml) selects `kata-study-local` and `kata-study-capacity-local`. Use eight vCPUs per guest, 16 GiB controller and 128 GiB worker, Kata-QEMU/overlayfs, [R03 node and manifest pins](columbo_on_continuum.md#provenance-and-retrieval), stock Metrics Server and `kubelet_insecure_tls: true`. Omit `pod_capacity`. The [collector](../../modules/benchmarks/kata_capacity/runtime.py) requires stock slot policy. It requests 1,000 replicas with a 6,000-second sleep, 420-second Job deadline and 240-second observation window.

```sh
python3 continuum.py projects/kata-isolation/r07-capacity-w1-p1000.yaml --output-dir /absolute/private/capacity-results
```

Review `worker-capacity.json`, `observations.json` and `cleanup.json`. Verify actual slots, system Pods, assigned and Running counts, CRI coverage and scheduler events by UID. Require no setup or route failures and a saturated observation with all owned slots Running and Pod-cap events. The two sequential Pod lists must agree on the active workload UIDs assigned to the worker for that poll to confirm saturation. Exclude a late assignment of this Job from background occupancy. Count phases from the first list. Check both lists for failures and include delayed setup events for previously observed Pod UIDs. A later successful start cannot clear an earlier failure.

Allow up to 150 seconds for the confirmed Job and its Pods to disappear. The first empty API check starts one 150-second wait for the remaining sandboxes and containers, including exited ones. Check both the API and CRI on every poll. A late reply or a remaining object at expiry leaves cleanup unverified, even if VM teardown succeeds.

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

Replay checks the resolved plan, guest bindings, image, commands, six polls, scheduler and runtime joins, foreground Job deletion and final absence. It accepts up to 128 MiB of native evidence and 4,096 commands, with a 2 MiB limit per file except the command ledger. A missing cleanup receipt blocks replay. A complete attempt can still be held after all commands match.

`stock_slots_verified` covers the observed slot limit only. Elapsed readings must fit the observation schedule. A copied result cannot independently establish command durations, cleanup deadlines, physical placement or host teardown. Keep the host checks with the run.
