# Kube Kata on Continuum

[Plan and status](../rework_kickoff.md) · [Kubernetes artifacts](columbo_on_continuum.md#explicit-software-inputs) · [Development results and holds](../development/rework_release_handoff.md#columbo-and-kata) · [R07 runnable cases](kata-isolation.md) · [R12 Wasm](wasm-memory.md)

R04 is the independent 100-Pod startup gate. R07 is the [thesis study](#br23-thesis-reproduction). R12 uses the runc software route for its own benchmark. Keep their configurations, instruments, outcomes and remaining work separate.

## Canonical maintained software inputs

Under [private software profiles](../guides/configuration_reference.md#file-model) assign one [`kube_kata` module](../../modules/software/kube_kata/descriptor.py) to the controller and all cloud workers. Use `kube_version: v1.27.0`, `kube_deployment: pod` and `cache_worker: true` for these cases. Supply [the correct node archive, manifest, seven Kubernetes pins and Flannel inputs](columbo_on_continuum.md#provenance-and-retrieval). Verify installed binaries and actual component identities. Source and timing differ from the historical shared archive.

| `runtime` | `runtime_filesystem` | Additional requirements and current scope |
| --- | --- | --- |
| `runc` | `overlayfs` | Omit `kata_artifact` and Jaeger. Supports the selected stress and Wasm routes. No `empty_kata` workload. |
| `kata-qemu` | `overlayfs` | Kata archive, nested KVM and Jaeger. `empty_kata` allows one or 100 applications. Supports R07 CPU and the [capacity procedure](kata-isolation.md#capacity-observation). |
| `kata-qemu` or `kata-fc` | `devmapper` | Same extra inputs and a [guest-owned thin pool](#br23-devmapper-startup-cases). Only one application for `empty_kata`. Firecracker requires devmapper. |

R07 [startup pilots](../rework_kickoff.md#r07-startup-pilots) passed on one, two and four workers for runc, QEMU/overlayfs and Firecracker. These three arms also passed [CPU](../rework_kickoff.md#r07-cpu-pilots) and [100-Pod memory](../rework_kickoff.md#r07-memory-pilots) pilots. Memory used one worker. QEMU/devmapper adds two separate startup controls at 100 Pods on one and two workers.

Use the [Kata 3.1.3 x86_64 archive](https://github.com/kata-containers/kata-containers/releases/download/3.1.3/kata-static-3.1.3-x86_64.tar.xz) from the tag resolving to `ee57732fe08504773b1b5474f2248834ae1fbd66`. Verify 149,377,196 bytes and the computed acquisition hash. The upstream release provided no publisher checksum. [SCOPE](../development/rework_release_handoff.md) `kata-3.1.3-jaeger1.47-inputs-20261117/` retains the metadata, archive and Jaeger 1.47 Linux/AMD64 evidence. Merge this fragment into the module’s `config` and keep one complete `image_pins` mapping.

```yaml
runtime: kata-qemu
runtime_filesystem: overlayfs
kata_artifact:
  archive: /absolute/operator/path/kata-static-3.1.3-x86_64.tar.xz
  sha256: 266c906222c85b67867dea3c9bdb58c6da0b656be3a29f9e0bed227c939f3f26
image_pins:
  # Include all seven Kubernetes image roles alongside this additional worker input.
  jaeger:
    source_ref: jaegertracing/all-in-one@sha256:232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf
    config_digest: sha256:fff73fa2c692ad543c12e1a356e6f6783d60858430e08841eb3cccb04d8bf1f6
```

Verify the guest copy before extraction. Preserve registry and pause settings. Require nested KVM and guest `/dev/kvm` for Kata, Ready nodes and Flannel, matching containerd configuration, selected RuntimeClass, executable identity and worker Jaeger queries. Check bounded retries and exact trace identity. The old parser assumed two StartVM spans and could accept incomplete control-plane data. A Running count alone cannot establish trace coverage.

<a id="optional-resource-metrics-for-r04"></a>

### Resource metrics for R04

For the [four R04 CSVs](#r04-csv-qualification) enable the stock [Metrics Server option](../../modules/software/kube_kata/metrics.py) and include its image pin alongside the existing pins. All four runtime and filesystem combinations support it. R12 and stress also require metrics. Private diagnostics are optional.

```yaml
resource_metrics:
  kubelet_insecure_tls: true
image_pins:
  # Keep the complete existing Kubernetes/Jaeger roles for the selected arm.
  metrics-server:
    source_ref: registry.k8s.io/metrics-server/metrics-server@sha256:78e46b57096ec75e302fbc853e36359555df5c827bb009ecfe66f97474cc2a5a
    config_digest: sha256:48d9cfaaf3904a3821b1e71e50d7cbcf52fb19d5286c59e0f86b1389d189b19c
```

Check the vendored [4,307-byte manifest](../../modules/software/kube_kata/metrics-server-v0.7.2.yaml), SHA-256 `f103539a54ed72efe66616afc74a8bfaed651703cb3918797599046af5617441` and [Apache-2.0 license](../../modules/software/kube_kata/metrics-server-v0.7.2.LICENSE) against [v0.7.2](https://github.com/kubernetes-sigs/metrics-server/releases/download/v0.7.2/components.yaml), source `096960107da4a1b2e2ec83b2ac3424248cfc0ad5`. The renderer binds the verified loopback image and explicit TLS choice, adding capture variables only for private images. Preserve 100m/200Mi requests, probes, RBAC, security, ports and 15-second resolution.

`kubelet_insecure_tls: true` reproduces the test cohort. Use false with an already trusted kubelet certificate chain. The supplied APIService’s `insecureSkipTLSVerify: true` concerns aggregation-server TLS separately. Within the 600-second readiness budget verify rollout, current Deployment/Pod/CRI/image, available `v1beta1.metrics.k8s.io`, assigned Node and control-plane component metrics and both `kubectl top nodes` and `kubectl top pods -n kube-system`.

**Optional R04 producer diagnostics.** The private capture path requires fresh 100-Pod Kata-QEMU/overlayfs with `resource_metrics.r04_selection_capture: true`, one controller and one worker. Replace the stock metrics pin with the exact admitted local OCI archive and matching dual-node or transport config. Bind node names in controller/worker order and preserve `/tmp/continuum-r04-selection.jsonl` from the mounted volume.

**Private shim clock.** For `clock_witness` supply `path` and `sha256` for the [exact 51,253,928-byte shim](../../modules/software/kube_kata/artifact.py). Require all phases on one local owner with Kata-QEMU/overlayfs. A singleton uses absent metrics or only `kubelet_insecure_tls: true` with stock metrics. For 100 Pods require **all** of the following.

- [R04 successor](columbo.md#r04-correlated-successor) node archive and manifest matching [the two exact pins](columbo_on_continuum.md#provenance-and-retrieval).
- `resource_metrics: {kubelet_insecure_tls: true, r04_selection_capture: true}`.
- Private transport archive with `R04_TRANSPORT_LEAF` and `R04_TRANSPORT_CONFIG` from [metrics.py](../../modules/software/kube_kata/metrics.py). Neither the public image nor the earlier private dual-node image satisfies this route.

Find the private shim under SCOPE `r04-kata-witness-nov30.g9WRuwMI/kata-shim-clock-witness` and the transport image under `r04-metrics-transport-build-20261127.Je8FYpKg/r04-private-dual-transport-observer.oci.tar`. Recheck hashes in the [`8373ad2` archive](../development/rework_release_handoff.md) at lines 469 and 712.

## R04 startup procedure

After [normal-user host admission](../guides/smoke_runner_isolation.md) supply `kata-r04-local.yaml` under both `~/.continuum/configs/profiles/environment/` and `~/.continuum/configs/profiles/software/`. Avoid a same-named file beside the experiment that shadows both profiles. Set `cpu_pin: true`, `delete_on_exit: true`, `guest_release: "22.04"`, `netperf: false` and private workspace, addresses and tools. The [case](../../configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml) uses two full-quota 8-vCPU/64-GiB guests without emulation. Verify allocatable physical cores, available RAM and nested KVM on each assigned host. Match the benchmark and software assignments. Use the successor to capture all thirteen markers. Select measurement inputs before launch.

```sh
python3 continuum.py configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml --output-dir /absolute/private/fresh-results
```

1. Check worker Pod slots, IPv4 PodCIDR after gateway and allocations, CPU and memory requests after existing demand and current available memory. Reserve 5 CPUs and 50,000 MiB for 100 × 50m/500Mi. Account for runtime overhead separately. Verify the pinned `ansk/empty` image and independent warmup (one Pod, four CPUs requested, 500 MiB, ten-second sleep) and its cleanup.
2. The [collector](../../modules/benchmarks/empty_kata/runtime.py) atomically creates the measured Job with parallelism and explicit completions 100, `backoffLimit: 0`, 180-second sleep and 2,400-second deadline. The archived workqueue omitted completions. Preserve this change in comparisons. A zero Job retry limit still allows the kubelet to retry sandbox creation for the same Pod. Check the original journal for earlier syncs even with CRI attempt zero.
3. For each initial Running Pod bind UID, attempt-zero container and sandbox IDs (CID/SID), exact VMM and shim processes and executable hashes. The 100-Pod route checks matching VMM PID from container and Ready sandbox. The singleton also checks the task list. Require matching native CRI and API Start and End messages, successful exits, trace anchors and guarded Job, Pod, sandbox and process cleanup. Verify deployment teardown separately. Record peak sampled Running independently of 100 completions.
4. Preserve `worker-capacity.json`, `measured.snapshots.json`, `measured.completed.json`, `measured.cleanup.json`, `runtime-proof.json`, `trace-proof.json`, `timing-inputs.json` and raw commands. Keep functional, trace, resource and clock outcomes separate. Replacement, missing live identity or uncertain cleanup holds the affected proof.

### Clock and resource collection

The [timing collector](../../modules/benchmarks/empty_kata/timing_inputs.py) retains `causal-inputs.json`, two guest clocks, controller brackets and authenticated attempt-zero Starts. Each observer requests 3 ms spacing during the first ten owner-monotonic seconds from its first valid sample, then 15 ms. R03 uses 1 ms. Check actual spacing and submission stagger.

- Start separate resource observers after warmup cleanup. Each observer waits 20 ms between clock requests for its first 90 seconds and then 100 ms, plus request time. This samples the baseline more closely before the causal observers join. Report actual spacing in both periods and account for the extra early SSH and CPU load when comparing older captures. Allow a 45-second settle after both are ready. Capture baseline before timing preflight. Use at least 45 seconds between ordinary acquisition starts. After success allow at most one right-edge sample at the cutoff after rechecking the Job UID and 100 completions. Respect the 900-second resource clock deadline, shutdown reserve within the 960-second observer limit, 32-sample cap, five-second sample and three-second command limits, 256 KiB response and 4 MiB read budgets.
- `resource-inputs.json` V2 binds eight commands per complete sample. Check Node UIDs and boots on both guests, API server, controller manager, scheduler and etcd Pod UIDs and containers before and after each read. Retain Metrics API quantities, timestamps and CPU windows, `/proc/stat`, `/proc/meminfo` and `free --bytes`. Use boot-bound owner `CLOCK_MONOTONIC_RAW` and guest raw/realtime brackets. Earlier seven-command V1 receipts lack worker OS observations. Never combine unverified clock domains.
- Require at least two advancing scrapes per source. A changed creation timestamp alone leaves the same stale observation. Expose conflicting duplicates, regressions, missing sources and gaps. After a successful baseline at most two proved transport timeouts may resume at later boundaries with partial receipts kept and coverage held. A third timeout, failed baseline, invalid identity or failed owner clock read stops acquisition. If the optional resource clock observers fail to start, preserve the error and raw readings. The collector clears the clock deadline and still attempts acquisition after ten seconds. Hold clock qualification.
- Only for existing private diagnostics bind both producer prefixes to the current Deployment, ReplicaSet, Pod, CRI image, process and live writer. Read after warmup cleanup before the resource window and again after closure before guarded Job deletion. Check prefix growth and preserve failed attempts and command references in `resource-metrics-producer.json`.

### Replay private shim clocks offline

The following diagnostics apply to private captures. Use the canonical directory containing `result.json` and `experiment_lock.json` in the intact portable bundle. Run from the repository root. All APIs here are under [`modules.benchmarks.empty_kata`](../../modules/benchmarks/empty_kata/).

```sh
python3 -c 'import json, sys; from modules.benchmarks.empty_kata.clock_replay import replay; print(json.dumps(replay(sys.argv[1])))' /absolute/path/to/invocation
```

- Start with `trace.r04_coverage(directory)`. Check the current 100-Pod union, unresolved codes, `causal`, `phase_export` and `resource_replay` where present. Authenticate ≤4,096 artifacts, 320 MiB aggregate and 32 MiB per file. Identity and CLOUD have a 64 MiB selected-read cap, with another 32 MiB for uncached KATA inputs. A failed projection can preserve earlier verified coverage.
- Check `clock_replay.replay(directory)` status and holds. `enclosed` binds actual worker boot, CID/SID, VMM and shim generation and the five tagged Jaeger operands. Verify `owner_bounds_ns` from both observers on the same owner boot. Separate actual realtime reads from SDK-synthesized ends. In `worker_monotonic_raw_edges` a positive lower bound establishes strict local order. Check `ordered_edges` independently. This gives no global calibration.
- `resource_producer_replay.replay(directory)` checks capture and phase bracketing separately, including V3 cutoff evidence and the measured Job deletion precondition. `resource_producer_values.replay(directory)` matches quantities to storage selections and decoder inputs. With `refine_clocks=True` check `clock_refinement.status` for `paired` and then each row. Require matching Nodes, boots and owner. Intersect resource and causal intervals where both cover an endpoint. Else retain the required resource interval. Disjoint intervals hold timing. A reproduced quantity can still have uncertain order.

### R04 CSV qualification

The [trace readers](../../modules/benchmarks/empty_kata/trace.py) export the four required CSV families. Verify the 100-Pod run, current trace identities, measured intervals, resource samples and cleanup. Report missing values and uncertain order where relevant. Optional producer and shim diagnostics do not gate these exports. See the [earlier results and limits](../development/rework_release_handoff.md#columbo-and-kata).

| Call with the invocation directory | Required evidence and historical comparison |
| --- | --- |
| `trace.r04_deployment_bounds_csv(directory)` | Require ordered boundaries for all 100 Pods. Emit fourteen elapsed bounds per Pod relative to the same `0400` origin, each with its source. The slots comprise thirteen markers plus application Start. |
| `trace.r04_kata_operands_csv(directory)` | Four deployment slots and four Kata slots per Pod. Join exact UID, CID/SID and trace ID. Authenticate the loopback command, request and body. Verify `?raw=true` on all 100 exact-ID queries to avoid [Jaeger adjustment](https://github.com/jaegertracing/jaeger/blob/ee6cc41ef62ba8f04de8a16431b43b620bdf571c/cmd/query/app/http_handler.go#L423-L459). The old rank join mispaired eleven positions on `009e45c4`. |
| `trace.r04_metrics_resource_csv(directory)` | Two Nodes and four control-plane sources. Keep producer windows, full timestamp precision, references, original quantities and gaps. Convert binary units explicitly and state rounding. The archive used 1,000 for Gi to Mi. The [decoder](https://github.com/kubernetes-sigs/metrics-server/blob/096960107da4a1b2e2ec83b2ac3424248cfc0ad5/pkg/scraper/client/resource/decode.go) may substitute request time. Producer identity and individual request attribution require separate checks. |
| `trace.r04_os_resource_csv(directory)` | Per guest, preserve `free` used/total and adjacent [CPU counters](https://docs.kernel.org/filesystems/proc.html). Sum first eight aggregate deltas and subtract idle for non-idle ticks. Account for iowait and avoid counting guest time twice. Check boot, tick rate, nondecreasing counters, gaps and ordered brackets. The archive used `100 − top idle`. |

For the thirteen adjacent intervals per Pod inspect `trace.r04_coverage(directory)['causal']['stages']` and the verified CLOUD rows. Keep same-clock raw ns and cross-clock signed bounds `[after.lower − before.upper, after.upper − before.lower]`. Separate overlap, reversal and missing enclosure. Never clip elapsed values.

Kata follows `2e1d6ed`. T0 is the unique earliest unreferenced rootSpan, T1/T2 first chronological StartVM start/end, T3 sole connect end, T4 second chronological ttrpc.StartContainer end. Preserve T1–T4 timestamps in microseconds, signed successive deltas from T0, spans and hashes. Keep these differences separate from worker-clock measurements.

The [archived resource filters](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/resource_manager/kubernetes/kubernetes.py) used a controller `date` before apply. Declare the successor’s native `0400` create origin and verify its enclosure across all 100 traces. For both resource projections use the open interval from one second before origin to 200 seconds after the first poll reporting the target number Running or Succeeded. Check V3 population, cutoff and clock fences, including the earliest CPU window and last complete interval. Measurements inside a window leave continuous coverage unproved.

## BR23 thesis reproduction

Reproduce Antonios Sklavos’s [published evaluation](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=33) on local QEMU before merge. Use one physical host per run. Review any distributed adaptation first. The three main arms are runc/overlayfs, Kata-QEMU/overlayfs and Kata-Firecracker/devmapper. Use the thesis for shapes and [archived inputs](https://github.com/atlarge-research/continuum/tree/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata) for unspecified settings. Resolve disagreements in sizing, pinning and protocols before comparing results. See [R07 procedures and remaining gaps](kata-isolation.md) for what runs today.

| Published result | BR23 runs and outputs |
| --- | --- |
| Startup, Figs. 5.1 and 5.6 | Run all three runtime configurations with one, two and four workers. Strong scaling uses 100 pods total, split 100/50/25 per worker. Weak scaling uses 25 pods per worker. Measure from workload submission until the last requested pod reaches Running and verify worker assignments. The four-worker inputs coincide in the archive. Share a run only if the effective configuration and measurement protocol agree. |
| Startup breakdown, Figs. 5.2–5.5 | Produce per-pod timing breakdowns from the two-worker, 100-pod runs for the three main configurations. Add the two-worker Kata-QEMU/devmapper run at 50 pods per worker. Join Kubernetes and applicable runtime trace records to each current pod identity on both workers. Flag missing phases and reject unrelated traces. Retain the previously agreed one-worker Kata-QEMU/devmapper case at 100 pods for the same-hypervisor storage comparison and the same-snapshotter hypervisor comparison. |
| Memory, Tables 5.1 and 7.1 | Use 100 pods on one worker for each of the three main runtime configurations. Regenerate the per-pod footprint estimate and its comparison with runc. Use the published count of 100 where the archive specifies 50. |
| CPU, Figs. 5.8 and 5.9 | For each main runtime, run 60-second stress workloads across one, two and four workers. Strong scaling uses eight pods total, split 8/4/2 per worker. Weak scaling uses eight pods per worker. Use [two vCPUs per VM](kata-isolation.md#cpu-comparison) in all cases, including two-worker strong Kata-QEMU. Share identical one-worker cases when both protocols agree. Plot end-to-end Job duration. Keep the pinned equivalent of the stress image listing in Fig. 5.7. |
| Derived results, Figs. 7.1 and 7.2 | Regenerate startup and CPU duration as percentages of the corresponding runc baseline. Figure 7.1 uses the 100-Pod strong startup cases. All six Figure 7.2 labels match Figure 5.9 weak-scaling ratios at the same worker count, supporting the [catalog pairing](../../projects/kata-isolation/cases.json). Record the source cases and calculation behind each fresh plotted value. |
| Reported capacity limit, Section 5.2 | The [four unsuccessful attempts](kata-isolation.md#capacity-observation) complete the bounded investigation for 1.0. Preserve the failures and report the limitation without a capacity estimate. No timeout trial is required. |

For [one-worker startup](kata-isolation.md#startup-comparison) use four pinned vCPUs and 16 GiB per VM at 25 Pods or eight pinned vCPUs and 64 GiB at 100 Pods. Pilot the largest worker counts before the sweep. Record native placement, physical pinning, resource policy, cache, versions, image digests and trace coverage. Have project analysis verify portable per-run evidence and regenerate the [comparison](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=46). Bring blocked cases and their figure impact to release review. Preserve failures and incomplete observations.

## BR23 devmapper startup cases

Use a fresh allocation per case. Configure the [owned guest pool](../../roles/resource_manager/kata_containers/files/devmapper.py) before image pulls and workload launch. Only the selected handler uses devmapper. Keep the global, runc and other Kata snapshotters on overlayfs. The root-owned guest receipt binds the software owner and guest UUID to sparse 20-GiB data and 10-GiB metadata files. Check actual allocated blocks and free space separately. Before reuse verify file identities, loop associations, mapping UUID/table and healthy counters. Reject conflicts without resetting storage.

Check tool, module and plugin availability, guest restore service, containerd Requires/After and pre-start checks. Exercise role repetition and verify the same backings before containerd starts after reboot. Require an actual fresh Pod tied to the selected RuntimeClass, VMM and thin snapshot and prove cleanup. The [singletons and reboot pilots](../development/rework_release_handoff.md#columbo-and-kata) passed bounded checks. The [two-worker pilots](../rework_kickoff.md#two-worker-startup) verified cache and measured snapshots on both workers for both hypervisors at 100 Pods. The [breakdowns](kata-isolation.md#two-worker-startup-breakdowns) keep raw Kata trace intervals separate. Document the measured scope and limitations.

QEMU/devmapper requires `sandbox_cgroup_only=true` and verified QEMU threads in the delegated sandbox scope. The policy changes resource accounting. Match it before attributing differences to storage at fixed hypervisor or hypervisor at fixed storage. Preserve both the [one-worker](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/strong_scalability/kata_qemu_devmapper/node_1_kata_qemu_devmapper.cfg) and [two-worker](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/strong_scalability/kata_qemu_devmapper/node_2_kata_qemu_devmapper.cfg) inputs.

## BR23 memory comparison

Use the same [terminating procedure](../../modules/benchmarks/mem_usage/runtime.py) for all three main arms. The [archived implementation](../../application/mem_usage/mem_usage.py) is historical. Match fresh worker sizing, effective limits, cache state and measurement conditions. Check slots, allocatable resources and overhead. Use one deployment, wait only for owned Pods with a bound, verify runtime, snapshotter and digest, then prove scoped cleanup.

Sample whole-worker `MemFree` after settling and for the same window with all 100 owned Pods simultaneously Ready. Preserve raw readings, counts, timing and background differences. Report the decrease per observed Pod as a footprint estimate including runtime effects. Fewer than 100 Ready is incomplete. Follow the [thesis method](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=36) and retain the [50-Pod runc](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/3_resource_usage/a_memory/runc.cfg) and [Kata](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/3_resource_usage/a_memory/kata_qemu_overlayfs.cfg) discrepancies.
