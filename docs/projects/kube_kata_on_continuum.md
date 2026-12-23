# Kube Kata on Continuum

[Plan and status](../rework_kickoff.md) · [Kubernetes artifacts](columbo_on_continuum.md#explicit-software-inputs) · [Development results and holds](../development/rework_release_handoff.md#columbo-and-kata) · [R07 runnable cases](kata-isolation.md) · [R12 Wasm](wasm-memory.md)

R04 is the independent 100-Pod startup gate. R07 is the [thesis study](#br23-thesis-reproduction). R12 uses the runc software route for its own benchmark. Keep their configurations, instruments, outcomes and remaining work separate.

## Canonical maintained software inputs

Assign one [`kube_kata` module](../../modules/software/kube_kata/descriptor.py) to the controller and all cloud workers. The [R04 software template](../../configs/profiles/software/kube-kata.yaml) selects the Kubernetes 1.27.0 [R04 successor](columbo_on_continuum.md#provenance-and-retrieval), `pod` deployment, `cache_worker: true`, Kata-QEMU/overlayfs, Jaeger and stock Metrics Server. R03 uses different component binaries.

| `runtime` | `runtime_filesystem` | Additional requirements and current scope |
| --- | --- | --- |
| `runc` | `overlayfs` | Omit `kata_artifact` and Jaeger. Supports the selected stress and Wasm routes. No `empty_kata` workload. |
| `kata-qemu` | `overlayfs` | Kata archive, nested KVM and Jaeger. `empty_kata` allows one or 100 applications. Supports R07 CPU and the [capacity procedure](kata-isolation.md#capacity-observation). |
| `kata-qemu` or `kata-fc` | `devmapper` | Same extra inputs and a [guest-owned thin pool](#br23-devmapper-startup-cases). Only one application for `empty_kata`. Firecracker requires devmapper. |

R07 [startup pilots](../rework_kickoff.md#r07-startup-pilots) passed on one, two and four workers for runc, QEMU/overlayfs and Firecracker. These three arms also passed [CPU](../rework_kickoff.md#r07-cpu-pilots) and [100-Pod memory](../rework_kickoff.md#r07-memory-pilots) pilots. Memory used one worker. QEMU/devmapper adds two separate startup controls at 100 Pods on one and two workers.

Use the [Kata 3.1.3 x86_64 archive](https://github.com/kata-containers/kata-containers/releases/download/3.1.3/kata-static-3.1.3-x86_64.tar.xz) from the tag resolving to `ee57732fe08504773b1b5474f2248834ae1fbd66`. Verify 149,377,196 bytes and the computed acquisition hash. The upstream release provided no publisher checksum. [SCOPE](../development/rework_release_handoff.md) `kata-3.1.3-jaeger1.47-inputs-20261117/` retains the metadata, archive and Jaeger 1.47 Linux/AMD64 evidence. The [template](../../configs/profiles/software/kube-kata.yaml) includes the archive digest and Jaeger image pins. The installer checks the guest copy before extraction. Kata requires nested KVM and guest `/dev/kvm`.

<a id="optional-resource-metrics-for-r04"></a>

### Resource metrics for R04

Use the [stock Metrics Server](../../modules/software/kube_kata/metrics.py) and the [vendored v0.7.2 manifest](../../modules/software/kube_kata/metrics-server-v0.7.2.yaml) for the four CSVs. The template includes the public pin. The manifest uses 15-second resolution. The software phase checks rollout, the Metrics API and data for the Nodes and control plane before proceeding.

`kubelet_insecure_tls: true` skips kubelet certificate verification in the isolated test cluster. Use `false` with a trusted kubelet certificate chain. The supplied APIService’s `insecureSkipTLSVerify: true` concerns aggregation-server TLS separately. The standard [R07](kata-isolation.md) and [R12](wasm-memory.md) metrics routes also use stock inputs.

## R04 startup procedure

1. Follow [host admission](../guides/smoke_runner_isolation.md). The [case](../../configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml) uses two full-quota cloud guests, each with eight pinned vCPUs and 64 GiB. Allow room for the base and host. Check nested KVM, Pod slots, IPv4 capacity, runtime overhead and worker resources. The 100 application requests alone total 5 CPUs and 50,000 MiB.
2. In `~/.continuum/configs/profiles/` copy [local QEMU](../../configs/profiles/environment/local-qemu-cpupin-delete-on-exit.yaml) to `environment/kata-r04-local.yaml`. Set `guest_release: "22.04"`, an exclusive QEMU workspace, bridge, placement, addresses, registry port and [tool paths](../guides/configuration_reference.md) under `provider.config.tools` for `guest_python_bundle`, `guest_python_manifest`, `regctl` and `flannel_manifest`. Keep CPU pinning and teardown enabled and Netperf and emulation disabled.
3. Copy the [template](../../configs/profiles/software/kube-kata.yaml) to `software/kata-r04-local.yaml`. Replace the seven paths under `/INPUT` with actual absolute paths to the node archive, manifest, four component OCI archives and Kata archive. Preserve the digests. Keep the two [profiles](../guides/configuration_reference.md#file-model) in their separate directories. A same-named file beside the experiment would shadow both.
4. Run all three phases from the checkout root with a separate owner-only results directory.

```sh
python3 continuum.py configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml --output-dir /absolute/private/fresh-results
```

The [collector](../../modules/benchmarks/empty_kata/runtime.py) runs and cleans up one warmup Pod. It submits the measured `ansk/empty` Job with parallelism 100, a 180-second sleep, `backoffLimit: 0` and a 2,400-second deadline. It specifies 100 completions explicitly. The archived workqueue omitted that field. Even with zero Job retries the kubelet can retry sandbox creation for the same Pod.

Check `result.json` for procedure `empty_kata`, 100 original completions, 100 bound sandboxes and 100 current trace anchors. Check workload cleanup and deployment teardown. The peak sampled Running count is a separate observation. Preserve the invocation including `experiment_lock.json`, the trace, runtime and timing inputs and all resource samples, including partial results on failure.

### R04 CSV qualification

Run this from the checkout root. Supply the canonical absolute directory containing `result.json` and a new private sibling directory. The [reader](../../modules/benchmarks/empty_kata/trace.py) checks one accepted run with successful teardown and prepares all four tables before writing. If a family is unavailable, inspect `trace.r04_coverage(directory)` and the individual readers below. A successful Job can still have incomplete timing or resource data.

```sh
python3 - /absolute/private/invocation /absolute/private/r04-tables <<'PY'
import sys
from pathlib import Path
from modules.benchmarks.empty_kata.trace import r04_csvs

tables = r04_csvs(Path(sys.argv[1]))
output = Path(sys.argv[2])
output.mkdir(mode=0o700)
for name, data in tables.items():
    (output / name).write_text(data, encoding="utf-8")
    print(name, len(data.splitlines()) - 1, "rows")
PY
```

| Individual reader in `modules.benchmarks.empty_kata.trace` | Interpretation |
| --- | --- |
| `r04_deployment_bounds_csv(directory)` | Fourteen boundaries per Pod including thirteen markers and application Start. Keep elapsed bounds relative to the same `0400` create origin. |
| `r04_kata_operands_csv(directory)` | Four deployment and four Kata entries per Pod. The join uses Pod, container, sandbox and trace identities. The [raw Jaeger queries](https://github.com/jaegertracing/jaeger/blob/ee6cc41ef62ba8f04de8a16431b43b620bdf571c/cmd/query/app/http_handler.go#L423-L459) avoid clock adjustment. The old rank join mispaired eleven positions on `009e45c4`. |
| `r04_metrics_resource_csv(directory)` | Two Nodes and four control-plane sources. Preserve quantities, timestamps, CPU windows and gaps. Convert binary units explicitly. The archive used 1,000 for Gi to Mi. The [decoder](https://github.com/kubernetes-sigs/metrics-server/blob/096960107da4a1b2e2ec83b2ac3424248cfc0ad5/pkg/scraper/client/resource/decode.go) may substitute request time. |
| `r04_os_resource_csv(directory)` | Per guest, `free` used/total and adjacent [CPU counters](https://docs.kernel.org/filesystems/proc.html). Sum the first eight aggregate deltas and subtract idle for non-idle ticks, including iowait and avoiding double counting guest time. The archive used `100 − top idle`. |

For the thirteen adjacent intervals per Pod inspect `trace.r04_coverage(directory)['causal']['stages']`. Keep same-clock raw ns and cross-clock signed bounds `[after.lower − before.upper, after.upper − before.lower]`. When bounds include zero, the order remains uncertain. The CSV still reports both times relative to submission. A reversal, missing identity or unenclosed event blocks that export. Never clip elapsed values.

Kata follows `2e1d6ed`. T0 is the unique earliest unreferenced rootSpan, T1/T2 first chronological StartVM start/end, T3 sole connect end, T4 second chronological ttrpc.StartContainer end. Preserve T1–T4 timestamps in microseconds, signed successive deltas from T0, spans and hashes. Keep these differences separate from worker-clock measurements.

The [archived resource filters](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/resource_manager/kubernetes/kubernetes.py) used a controller `date` before apply. The successor uses `0400`. Keep complete resource acquisitions inside the open interval from one second before this origin to 200 seconds after the first poll reporting the target number Running or Succeeded. Discrete samples leave activity between reads unknown.

The [archived collector](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/resource_manager/kube_kata/cloud/resource_usage.py#L175-L185) stopped on a column count mismatch. When a valid Metrics API list omits an expected source, the CSV retains its identity and query with blank fields from `metrics_timestamp` through `advancing`. Leave these cells empty. Check `trace.r04_coverage(directory)['resource_replay']` for `observations_with_gaps` and each sample’s `missing` list. All six sources must appear in the reporting window and each must have at least two distinct advancing readings across the capture. Failed reads and timeouts still block resource export.

### Development example and limits

The stock Metrics Server run at `bd00a4a2` on node1 (20 physical cores) used the template with worker caching. All 100 Pods completed. The reader exported 1,400 deployment and 800 Kata rows. For one Pod the `0204` to `0500` interval spanned −59,515 to 12,029,777 ns. The other 99 chains were ordered. The 30 Kubernetes rows include 29 readings and one gap for the worker on attempt 2. All 18 OS rows were available.

The earlier stock run at `2dc6be15` on node2 (Xeon Silver 4210R) used `cache_worker: false`. It completed 100 applications and recorded 100 trace anchors. Reprocessing gave 1,400 deployment, 800 Kata, 30 Kubernetes and 18 OS rows. Keep results separate by cache setting and host. Resource row counts depend on the sampled window.

The later cached pilot at `30568d70` used a private shim and a modified Metrics Server. It produced all four tables. An uncached pilot on that revision left one of 100 deployment chains unordered and lacked a worker resource observation. See the [development evidence](../development/rework_release_handoff.md#columbo-and-kata). Neither private diagnostic is needed for the standard procedure.

### Replay private shim clocks offline

For an existing private capture, [`clock_replay.replay(directory)`](../../modules/benchmarks/empty_kata/clock_replay.py) checks worker-local clock bounds. [`resource_producer_replay.replay(directory)`](../../modules/benchmarks/empty_kata/resource_producer_replay.py) and [`resource_producer_values.replay(directory)`](../../modules/benchmarks/empty_kata/resource_producer_values.py) check sample selection and values. A reproduced quantity can still have uncertain order. Interpret clock domains separately.

## BR23 thesis reproduction

Use local QEMU on one physical host per run for the selected cases from Antonios Sklavos’s [published evaluation](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=33). The three main arms are runc/overlayfs, Kata-QEMU/overlayfs and Kata-Firecracker/devmapper. Use the thesis for shapes and [archived inputs](https://github.com/atlarge-research/continuum/tree/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata) for unspecified settings. See the [R07 profiles, procedure and development comparison](kata-isolation.md) for the documented changes to sizing, pinning and measurement.

| Published result | BR23 runs and outputs |
| --- | --- |
| Startup, Figs. 5.1 and 5.6 | Run all three runtime configurations with one, two and four workers. Strong scaling uses 100 pods total, split 100/50/25 per worker. Weak scaling uses 25 pods per worker. Measure from workload submission until the last requested pod reaches Running and verify worker assignments. The four-worker inputs coincide in the archive. Share a run only if the effective configuration and measurement protocol agree. |
| Startup breakdown, Figs. 5.2–5.5 | Produce per-pod timing breakdowns from the two-worker, 100-pod runs for the three main configurations. Add the two-worker Kata-QEMU/devmapper run at 50 pods per worker. Join Kubernetes and applicable runtime trace records to each current pod identity on both workers. Flag missing phases and reject unrelated traces. Retain the previously agreed one-worker Kata-QEMU/devmapper case at 100 pods for the same-hypervisor storage comparison and the same-snapshotter hypervisor comparison. |
| Memory, Tables 5.1 and 7.1 | Use 100 pods on one worker for each of the three main runtime configurations. Regenerate the per-pod footprint estimate and its comparison with runc. Use the published count of 100 where the archive specifies 50. |
| CPU, Figs. 5.8 and 5.9 | For each main runtime, run 60-second stress workloads across one, two and four workers. Strong scaling uses eight pods total, split 8/4/2 per worker. Weak scaling uses eight pods per worker. Use [two vCPUs per VM](kata-isolation.md#cpu-comparison) in all cases, including two-worker strong Kata-QEMU. Share identical one-worker cases when both protocols agree. Plot end-to-end Job duration. Keep the pinned equivalent of the stress image listing in Fig. 5.7. |
| Derived results, Figs. 7.1 and 7.2 | Regenerate startup and CPU duration as percentages of the corresponding runc baseline. Figure 7.1 uses the 100-Pod strong startup cases. All six Figure 7.2 labels match Figure 5.9 weak-scaling ratios at the same worker count, supporting the [catalog pairing](../../projects/kata-isolation/cases.json). Record the source cases and calculation behind each fresh plotted value. |
| Reported capacity limit, Section 5.2 | The [four unsuccessful attempts](kata-isolation.md#capacity-observation) complete the bounded investigation for 1.0. Preserve the failures and report the limitation without a capacity estimate. No timeout trial is required. |

For [one-worker startup](kata-isolation.md#startup-comparison) use four pinned vCPUs and 16 GiB per VM at 25 Pods or eight pinned vCPUs and 64 GiB at 100 Pods. The [development cases](kata-isolation.md#development-comparison) already cover one, two and four workers. Record native placement, physical pinning, resource policy, cache, versions, image digests and trace coverage. Use the project readers to regenerate the [comparison](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=46). Preserve failures and show gaps in the affected outputs.

## BR23 devmapper startup cases

Use a fresh allocation per case. Configure the [owned guest pool](../../roles/resource_manager/kata_containers/files/devmapper.py) before image pulls and workload launch. Only the selected handler uses devmapper. Keep the global, runc and other Kata snapshotters on overlayfs. The root-owned guest receipt binds the software owner and guest UUID to sparse 20-GiB data and 10-GiB metadata files. Check actual allocated blocks and free space separately. Before reuse verify file identities, loop associations, mapping UUID/table and healthy counters. Reject conflicts without resetting storage.

Check the selected RuntimeClass, VMM, thin snapshot and cleanup. The guest restore service verifies the pool before containerd starts after reboot. The [singletons and reboot pilots](../development/rework_release_handoff.md#columbo-and-kata) passed bounded checks. The [two-worker pilots](../rework_kickoff.md#two-worker-startup) verified cache and measured snapshots on both workers for both hypervisors at 100 Pods. The [breakdowns](kata-isolation.md#two-worker-startup-breakdowns) keep raw Kata trace intervals separate. Document the measured scope and limitations.

QEMU/devmapper requires `sandbox_cgroup_only=true` and verified QEMU threads in the delegated sandbox scope. The policy changes resource accounting. Match it before attributing differences to storage at fixed hypervisor or hypervisor at fixed storage. Preserve both the [one-worker](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/strong_scalability/kata_qemu_devmapper/node_1_kata_qemu_devmapper.cfg) and [two-worker](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/1_startup_performance/strong_scalability/kata_qemu_devmapper/node_2_kata_qemu_devmapper.cfg) inputs.

## BR23 memory comparison

Use the same [terminating procedure](../../modules/benchmarks/mem_usage/runtime.py) for all three main arms. The [archived implementation](../../application/mem_usage/mem_usage.py) is historical. Match fresh worker sizing, effective limits, cache state and measurement conditions. Check slots, allocatable resources and overhead. Use one deployment, wait only for owned Pods with a bound, verify runtime, snapshotter and digest, then prove scoped cleanup.

Sample whole-worker `MemFree` after settling and for the same window with all 100 owned Pods simultaneously Ready. Preserve raw readings, counts, timing and background differences. Report the decrease per observed Pod as a footprint estimate including runtime effects. Fewer than 100 Ready is incomplete. Follow the [thesis method](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=36) and retain the [50-Pod runc](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/3_resource_usage/a_memory/runc.cfg) and [Kata](https://github.com/atlarge-research/continuum/blob/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata/3_resource_usage/a_memory/kata_qemu_overlayfs.cfg) discrepancies.
