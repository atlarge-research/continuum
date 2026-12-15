# Kube Kata On Continuum

Current policy is `docs/rework_milestone_release_plan.md`; factual status is `docs/release_certification_matrix.md`. Use the normal-user exports/procedure in `docs/smoke_runner_isolation.md`. Dated results below remain historical; they do not certify the migrated candidate or every legacy Kata variant.

## Purpose

This document records the first rework slice for the legacy Kata startup experiments. The slice is intentionally narrow: local QEMU, `kube_kata`, `empty_kata`, `kata-qemu`, `overlayfs`, two cloud VMs, and the minimal startup benchmark shape from:

```text
configuration/experiment_kata/1_startup_performance/strong_scalability/node_1_kata_qemu_overlayfs.cfg
```

It is not evidence for every legacy Kata experiment, every runtime/filesystem combination, or broader resource-usage sweeps.

## Current functional hundred-pod increment

The selected `configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml` uses the ordinary canonical CLI with operator-owned `kata-r04-local` environment and software profiles under the existing private profile lookup. Supply the allocated addresses, dedicated workspace and qualified tools in the environment profile, with `cpu_pin: true`, `delete_on_exit: true` and `guest_release: "22.04"`. Supply the complete corrected `kube_kata` software configuration and artifacts described below in the software profile. Run `python3 continuum.py configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml --output-dir /absolute/private/fresh-results` through the qualified launcher after the assigned host and allocation are admitted.

This development increment keeps the two 8-vCPU/64-GiB cloud guests, Kata QEMU/overlayfs, one separate warmup and the pinned `ansk/empty` image. The measured Job is atomically created and explicitly sets both parallelism and completions to 100 with zero retries. The recovered workqueue-style Job omitted completions, so the new completion contract is a declared producer correction. Every initial Pod must be observed Running and bound to its current UID, attempt-zero CID/SID, Kata VMM/shim identities and exact executable hashes. All 100 require matching native CRI and API start/end messages, successful exits, current trace identity anchors and owned Job/Pod/sandbox/process cleanup. Kubernetes snapshots report the observed peak Running count without imposing momentary 100-Pod simultaneity.

Current worker Pod slots, Ready Flannel, usable IPv4 PodCIDR headroom after its gateway and existing allocations, allocatable requests and available guest memory are checked before the workload. These checks establish admission headroom rather than predicting actual Kata memory use. For the measured hundred-pod case, the exact running container and ready sandbox must report the same host VMM PID before the process check. Bounded native and loopback trace batches preserve raw responses. Replacement, missing while-running identity, incomplete logs, missing anchors or uncertain cleanup hold the functional result. The singleton path retains its separate task-list check.

The normal run on `1a87a2f` completed all 100 measured Pods with exact native runtime identities, a portable result and verified cleanup of the test guests. The offline replay at `9d500fa` binds all 13 selected marker identities on that bundle. [Native result and replay](rework_release_handoff.md#r04-raw-capture-and-r07-alternate-port-retry--november-24-2026)

Reviewed `3397d14` extends the measured startup with a separate `causal-inputs.json` receipt for raw observer files, attested attempt-zero Starts and controller read brackets. The 91 affected tests cover the collector contracts. R04 requests 3 ms sampling for the first 10 owner-monotonic seconds after each observer's first successful sample, then 15 ms; R03 retains its 1 ms default. Raw rows retain the evidence needed to check actual first-sample-to-submission stagger. This pacing requires a fresh coordinated capture and replay. Clock calibration, fourteen-stage timing semantics, Kata phase timings, all four legacy CSV families, resource measurements and scientific comparisons remain open.

For complete successor captures with verified causal inputs, the optional offline report also preserves the thirteen historical marker boundaries followed by the bound application Start, their original source references and thirteen adjacent intervals per Pod. Same-clock pairs retain raw elapsed nanoseconds. Cross-clock pairs retain signed bounds `[after.lower - before.upper, after.upper - before.lower]` without clipping or midpoint estimates. Strictly positive ordering, interval overlap, reversal and events outside observer enclosure remain distinct; a held pair affects its own Pod's ordering report. Node, boot and clock bindings are rechecked using the existing authenticated operands without another artifact read. Older incomplete and noncausal variants keep their previous behavior. These ordering observations leave calibration, timing semantics, all legacy CSV families and scientific qualification false.

The existing `r04_coverage(directory)` replay additionally returns an optional `phase_export` with separate CLOUD and KATA statuses and exact Pod UID/name/CID/SID rows. CLOUD assigns the fourteen already authenticated boundaries to the historical semantic slot names, preserving raw nanoseconds, source references and adjacent signed bounds. KATA authenticates each retained exact-ID Jaeger command, request, base64 response and `trace-proof.json` anchor, then selects operands within that same CID/SID trace. The pinned `2e1d6ed` helper takes T0 from the first chronological span (verified here as a unique earliest unreferenced `rootSpan`), T1/T2 from the first chronological `StartVM` start/end, T3 from the sole `connect` end and T4 from the second chronological `ttrpc.StartContainer` end. The four named slots retain T1–T4 raw microsecond timestamps and the signed T0→T1 through T3→T4 differences, with span IDs and raw source hashes. These slot labels follow the pinned source, including its CLOUD label mapping; they establish no new instrumentation semantics. This replaces the archived positional trace/Pod sort-and-zip with explicit identities and does not manufacture legacy elapsed-second CSVs. Existing identity/CLOUD reads retain their 64-MiB selected-read cap; the optional KATA projection has a separate 32-MiB incremental cap over uncached authenticated roles, bounded to 96 MiB combined within a 320 MiB aggregate bundle limit and a 32 MiB per-file limit. Missing, inconsistent or over-budget new operands hold that projection while retaining prior replay coverage and qualification semantics. Clock calibration, scientific results, the two resource series and complete four-family acceptance remain open.

### Replay private shim clocks offline

For an instrumented hundred-Pod invocation with the private QEMU shim and the two clock observers, pass the directory containing `result.json` and `experiment_lock.json` to the reader. The bundle can be moved intact. Run from the repository root.

```bash
python3 -c 'import json, sys; from modules.benchmarks.empty_kata.clock_replay import replay; print(json.dumps(replay(sys.argv[1])))' /absolute/path/to/invocation
```

Check `status` and `holds` before using the report. An `enclosed` result binds each Pod to its live CRI sandbox, VMM and shim generation, replays the raw Jaeger tags for T0 through T4 and verifies the recorded witness. Each `owner_bounds_ns` pair intersects two finite observation windows on the same owner boot. The reader projects the actual guest realtime bracket, keeping the SDK's synthesized end timestamp separate. Missing or conflicting evidence yields `held`.

Read `worker_monotonic_raw_edges` for signed local duration bounds. A positive lower bound establishes strict order. Check `ordered_edges` independently of enclosure. Neither result qualifies global clock alignment, resource samples, scientific comparison or the four CSV exports. The reader leaves all original evidence and export decisions unchanged.

## Canonical maintained software inputs

The canonical `modules/software/kube_kata/` software path initially supports `runtime: runc` or `runtime: kata-qemu`, with explicit `runtime_filesystem: overlayfs`, one assigned cloud controller and at least one assigned cloud worker. It uses the corrected Columbo node archive and four local OCI component images through the same explicit `node_artifact` and seven-role `image_pins` contract as [kubecontrol](columbo_on_continuum.md#br23-instrumented-kubernetes). Remaining Kubernetes and Flannel images retain their pinned stock inputs. Supply these operator-owned paths and pins through the existing private software profile lookup and admitted normal CLI; no personal-path fallback is used. The legacy public software profile below does not supply these canonical artifact inputs. The selected hundred-pod experiment now requires explicit private profiles as described below.

This is a maintained experiment with changed instrumentation and build inputs. The historical shared node archive has SHA-256 `bbae85b5c1c7a5bc288adcc0289d13b2a8923b000031dfac0e0e65e5b487786d`, with nested instrumented source SHA-256 `8d2d2d4c5c8cd57a2ad5c4b47714abd5c1127d4c7543a092e4344eb9a0cd5a38`. The corrected cohort derives from recovered source `1b4ffff113e941f5197a7161b86e04f85ce40795` with the reviewed correlated instrumentation patch and new binaries; adopting it for matched runc, QEMU and future Firecracker arms does not establish historical binary or timing equivalence. Reuse its passive archive checks and guest native loader/relocation/version checks before node replacement. Kata qualification remains separate from Columbo's accepted software trial.

For the QEMU arm, add the following fields to the complete software configuration. Acquire the [official Kata 3.1.3 static archive](https://github.com/kata-containers/kata-containers/releases/download/3.1.3/kata-static-3.1.3-x86_64.tar.xz) as an operator input and verify its 149,377,196 bytes and SHA-256 before use. This is a computed acquisition pin; the upstream release metadata exposes no publisher checksum asset. The annotated release tag resolves to source commit `ee57732fe08504773b1b5474f2248834ae1fbd66`. The local archive and upstream metadata are preserved under existing SCOPE `kata-3.1.3-jaeger1.47-inputs-20261117/`. The Jaeger pin below is the acquired Linux/amd64 leaf, separately verified against its image config; it does not prove that a historical run used identical bytes.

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

The runc arm omits `kata_artifact` and the Jaeger image role and starts neither Kata nor Jaeger. The Kata arms install the pinned release, verify the guest copy before extraction, preserve the admitted registry and pause settings, and check the resulting runtime, RuntimeClasses, KVM device, node readiness and Jaeger queries. The canonical one-Pod benchmarks completed with native runtime, storage, trace and cleanup checks for Firecracker/devmapper and the corrected QEMU/devmapper route. Separate development runs repeated the Kata role and successfully ran a fresh workload against the same pool after worker reboot for both routes. The R04 benchmark selects Kata-QEMU/overlayfs. Tracing recovery, full R04 timing, the matched thesis matrix and exact frozen-candidate acceptance remain due. [One-Pod devmapper evidence](rework_release_handoff.md#one-pod-kata-devmapper-benchmarks--november-24-2026) · [QEMU reboot](rework_release_handoff.md#kata-qemu-devmapper-worker-reboot--november-24-2026) · [Firecracker reboot](rework_release_handoff.md#kata-firecracker-devmapper-worker-reboot--november-25-2026)

The QEMU/devmapper functional route sets `sandbox_cgroup_only=true` in the pinned Kata runtime configuration and requires the effective value in the one-Pod runtime proof. The passing development run observed the current QEMU threads in the delegated sandbox scope. This configuration groups sandbox processes under one cgroup and changes host resource accounting relative to the default policy. Storage-only or hypervisor comparisons require equivalent cgroup policy across their selected arms.

### Optional resource metrics for R04

Resource metrics are an explicit software option for either maintained runc or Kata-QEMU/overlayfs. Omitting the option preserves the current two/three actions and nine/ten images. Selecting it adds one controller-only action and one image slot; it does not start a benchmark or qualify the one-pod or 100-pod workflows.

```yaml
resource_metrics:
  kubelet_insecure_tls: true
image_pins:
  # Keep the complete existing Kubernetes/Jaeger roles for the selected arm.
  metrics-server:
    source_ref: registry.k8s.io/metrics-server/metrics-server@sha256:78e46b57096ec75e302fbc853e36359555df5c827bb009ecfe66f97474cc2a5a
    config_digest: sha256:48d9cfaaf3904a3821b1e71e50d7cbcf52fb19d5286c59e0f86b1389d189b19c
```

The module includes the exact 4,307-byte [official v0.7.2 manifest](https://github.com/kubernetes-sigs/metrics-server/releases/download/v0.7.2/components.yaml), SHA-256 `f103539a54ed72efe66616afc74a8bfaed651703cb3918797599046af5617441`, and its [Apache-2.0 license](../modules/software/kube_kata/metrics-server-v0.7.2.LICENSE). Upstream version source is `096960107da4a1b2e2ec83b2ac3424248cfc0ad5`; acquisition metadata and public image notices remain in existing SCOPE `kata-3.1.3-jaeger1.47-inputs-20261117/`. These are current maintained inputs, without historical image equivalence. The renderer substitutes only the verified loopback image reference and, when explicitly true, appends `--kubelet-insecure-tls`. It preserves upstream 100m/200Mi requests, probes, security settings, RBAC, ports and 15-second resolution.

The example explicitly retains the legacy private test cohort's insecure kubelet-serving TLS choice; use `false` only with a kubelet certificate chain already trusted by Metrics Server. This is separate from the supplied APIService's `insecureSkipTLSVerify: true`, which applies to aggregation-server TLS and remains unchanged. Installation requires actual rollout, current Deployment/Pod/CRI/image binding, available `v1beta1.metrics.k8s.io`, metrics for all assigned nodes and control-plane components, and successful native `kubectl top nodes` and `kubectl top pods -n kube-system`. Readiness has one 600-second budget with individually bounded queries. These sampled values support the existing resource CSV workflow; they are not calibrated resource measurements. Native compatibility and the benchmark's four CSV families still require fresh qualification.

The private R04 development profile opts in with `resource_metrics.r04_selection_capture: true` and supplies the exact local dual-node OCI archive from the [reviewed build](rework_release_handoff.md#private-r04-dual-node-metrics-server-build). The software plan admits it only for the fresh hundred-Pod `empty_kata` benchmark on the two assigned Kata QEMU overlayfs guests. The Metrics Server Deployment uses the controller and worker names in that order and writes the private receipt to `/tmp/continuum-r04-selection.jsonl` in its mounted temporary volume. The source identifier remains owner-private.

The opted-in benchmark reads the mounted producer receipt after warmup cleanup and before opening the resource window. It reads the receipt again after closing that window and before the guarded measured Job deletion. Each read rechecks current Nodes, the producer Deployment, ReplicaSet, Pod, CRI image and process, and the mounted file's live writer. `resource-metrics-producer.json` records the exact command references and whether both snapshots show the same writer and a growing prefix. It retains failed attempts and references the separate resource-clock artifacts.

Run `modules.benchmarks.empty_kata.resource_producer_replay.replay(directory)` on a portable result to rebind both prefix reads to their original native commands and the exact locked image and guest routes. It reports producer acquisition and phase bracketing separately. Phase bracketing requires the V3 resource-clock and cutoff evidence and the exact measured Job deletion precondition.

`modules.benchmarks.empty_kata.resource_producer_values.replay(directory)` matches original aggregate responses to retained storage selections and reconstructs the quantities from the cited decoder inputs. It checks the two Node UIDs, the four system Pod query UIDs and the actual decoder route. Kubelet sample timestamps and Metrics Server HTTP timing use their respective guest-clock observations. The report records quantity matches, discrete bounded operands and historical-window eligibility separately. Scrape-time container identity, individual HTTP request identity, continuous coverage and scientific qualification remain held.

For the same saved result, `resource_producer_values.replay(directory, refine_clocks=True)` also uses the authenticated causal observations. Check `clock_refinement.status` for `paired`, then check each row's `status`. Pairing requires matching guest identities, boots and owner reference. Each timestamp still requires a resource observation. Where the causal observer covers an endpoint, the reader intersects both owner intervals for that endpoint. Elsewhere it keeps the original resource bound. The same rule applies to the millisecond kubelet sample, the producer scrape and storage selection. Conflicting intervals hold the affected timing. A reproduced quantity can still have uncertain timing. The default call preserves the original report.

The hundred-Pod benchmark now retains optional raw `resource-inputs.json` evidence alongside timing receipts. After warmup cleanup and settling, before timing preflight, it binds both current Node UIDs/boots and the exact singleton API server, controller manager, scheduler and etcd Pod UIDs/container IDs, then captures a baseline. Existing post-binding/Start loop boundaries can acquire another sample at least five owner-monotonic seconds after the previous acquisition began; missed opportunities produce gaps rather than catch-up reads. Each acquisition is bounded by its aggregate deadline and the current phase and clock deadlines. Complete samples include fresh identity checks before and after. Sampling stops with all 100 authenticated Starts, causal-window closure, a terminal resource failure or the fixed 32-sample cap. A final read is allowed only after verified foreground clock shutdown and when minimum spacing permits; its relation or skip reason is explicit. Resource failures and missing/duplicate/changed identities hold resource evidence independently of functional completion and cleanup.

Each sample references the original scoped command stdout/stderr receipts for raw Node Metrics on both nodes, kube-system Pod Metrics for the four exact names/UID bindings, and guest `/proc/stat`, `free --bytes`, `/proc/meminfo` and boot readbacks. Producer timestamps, windows and quantity strings are preserved. Advancing scrapes are checked independently for each of the six selected sources. Equal producer data with only `metadata.creationTimestamp` changed remains one stale scrape. Missing sources, conflicting duplicates, regressing timestamps, capture brackets and unobserved gaps remain explicit. The raw-read budget is 4 MiB, with 256-KiB successful responses. The historical OS series covered every guest in `cloud_ssh`, including the worker. A CPU delta from retained `/proc/stat` counters must account for iowait and avoid double-counting guest counters already included in user/nice. Runs below 100 Pods retain their previous behavior.

For a portable hundred-Pod result with a resource receipt, `r04_coverage` adds `resource_replay`. It verifies the command order around measured Job submission, the controller and worker identities and the original response streams, then rebuilds each complete sample. The report retains producer metadata and units, aggregate `/proc/stat` CPU counters and the six `free --bytes` memory values in native field order. A held report retains the verified prefix and identifies missing sources or the failed tail. `observations_verified` describes discrete sampled data. Clock, continuous coverage and CSV qualification require separate evidence.

New hundred-Pod captures emit `KataR04RawResourceInputsV2`. The collector uses eight commands per complete sample, including a worker OS read. The aggregate budget is five seconds, with at most three seconds per command. Each guest binds its boot before and after `/proc/stat`, `/proc/meminfo` and `free --bytes`. Each read retains the guest raw-monotonic and realtime start/end stamps. The owner records resource acquisition and command brackets on boot-bound `CLOCK_MONOTONIC_RAW`, the causal observers' reference clock. The sample deadline and spacing still use the existing monotonic scheduling clock. Replay validates the exact command/VM order, enclosing owner brackets and guest boot and read order. Retained v1 receipts still replay with their seven original commands and controller OS evidence.

For the hundred-Pod case, a separate pair of foreground clock observers starts after warmup cleanup. The resource baseline follows a 45-second settle after both observers are ready. Each observer waits 100 ms between clock requests. The actual interval includes request time. The resource measurements themselves retain their separate 45-second spacing. They normally stop after the final resource acquisition. A 900-second deadline independently requests both stops, leaving a shutdown reserve within the 960-second native observer limit. Their raw receipts and pins have distinct resource roles. Earlier resource or causal observations remain available if the new observers fail. Replay checks each resource acquisition against both owner fences and reports any encoded Metrics CPU window that falls outside its provisional guest wall range. The comparison includes the timestamp's full encoded precision. Metrics producer identity and continuity require independent proof.

Up to two native transport timeouts after a complete baseline may leave a measured gap and resume at a later ordinary sampling boundary. The partial command streams and scoped timeout receipt remain in the portable bundle. Replay verifies the successful prefix and failed command binding, then resumes from the last accepted Metrics and OS observations. It reports the original attempt numbers and keeps resource coverage held. A third timeout, a failed baseline, a sample clock error or an invalid resource identity ends sampling.

### R04 CSV qualification

The reference is `2e1d6ed1022b660beb5b859fb8d21e327d8e97c7`. Its elapsed origin is the controller's separate `date +'%s.%N'` immediately before `kubectl apply`. The successor retains the instrumented `0400` marker for the measured `kubectl create` in the controller guest. A successor export must declare its origin and carry the measured clock bounds. The two resource operand exporters verify the same enclosed native `0400` submission across all 100 Pod traces, then apply the independently verified V3 cutoff and resource clock fences. Deployment and Kata retain their complete ordered-stage requirements. Both archived resource readers filter existing polls to an open interval. The lower bound is one second before the origin. The upper bound is 200 seconds after the controller timestamp for the first poll that reports the target count of Running or Succeeded Pods. [Archived origin and resource filters](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/resource_manager/kubernetes/kubernetes.py)

| CSV family | Preserved operands and acceptance checks |
| --- | --- |
| Deployment `*_dataframe.csv` | The reference writes Pod and container columns and fourteen elapsed-second slots. For both retained hundred-Pod runs, replay verifies the ordering and carries cross-clock interval bounds. Qualify the slot semantics, common origin and elapsed-clock uncertainty before emitting calibrated values. Preserve identity and emit bounds when a point value is unsupported. |
| Kata `*_dataframe_kata.csv` | The reference writes four deployment fields and four Kata timestamp fields. Join by exact Pod UID, current CID/SID and trace ID. The archived rank-based join pairs the wrong identities at eleven positions for `009e45c4`. All 500 selected timestamps per run fall numerically within the worker observer range. Selected span processes identify the exporter and library, so binding the span producer and boot to that clock remains required. |
| Kubernetes `*_dataframe_resources.csv` | The reference writes controller poll time plus CPU millicores and memory from `kubectl top` for both Nodes and the four control-plane components. Replay contains exact producer quantities, times and CPU windows per source. Carry producer identity, timestamp precision, stale repeats and missing samples through the export. Use exact binary memory-unit conversion and specify display rounding. The historical collector's Gi-to-Mi conversion used 1000. |
| OS `*_dataframe_resources_os.csv` | The reference concatenates each guest's poll-time rows with guest-qualified CPU and memory percentage columns. The historical script uses `100 - top idle` and the `free` used/total ratio. Both retained runs contain nine positive aggregate counter intervals on the controller. Qualify boot-bound reads on both guests and the delta estimator and memory definition before comparing these rows with the archived values. |

Both preserved v1 captures verify all 1,300 adjacent deployment intervals. The cross-clock interval widths span 8.118–35.234 ms in `95c36ffa` and 8.197–32.243 ms in `009e45c4` when rounded to three decimals. Their resource acquisition brackets use owner `CLOCK_MONOTONIC`, while the causal clock envelopes use `CLOCK_MONOTONIC_RAW`. Their OS command has no guest clock brackets. Each run's resource baseline precedes timing preflight. Under the provisional Node/Pod-to-guest clock mapping, none of the six Metrics CPU windows is fully enclosed in its respective observed wall range in the first five samples of `95c36ffa`. The captured Metrics timestamps have one-second precision plus a separate, finer-grained CPU window duration. The numerical comparison uses the encoded endpoints. Future coverage checks must include that timestamp uncertainty. [Metrics Server timing and Node history](https://github.com/kubernetes-sigs/metrics-server/blob/v0.7.2/pkg/storage/node.go) · [Kubernetes time serialization](https://github.com/kubernetes/apimachinery/blob/v0.30.0/pkg/apis/meta/v1/time.go#L130-L140)

Two adjacent worker kubelet proxy bodies from `cd907557` reproduce one NodeMetrics row. CPU and memory timestamps agree within each body. The 13.932-second counter interval yields `6380733275n`, and final raw memory converts exactly to `6807604Ki`. The retained worker clock encloses both millisecond endpoints and matches the Node UID and boot on both sides of the diagnostic reads. Metrics Server uses one timestamp field for CPU and memory and can substitute the request time when the exposition lacks a timestamp. Keep both raw timestamps when reconstructing future rows. The independent Metrics Server requests and full source coverage remain open. [Pinned Metrics decoder](https://github.com/kubernetes-sigs/metrics-server/blob/096960107da4a1b2e2ec83b2ac3424248cfc0ad5/pkg/scraper/client/resource/decode.go) · [Pinned rate and memory calculation](https://github.com/kubernetes-sigs/metrics-server/blob/096960107da4a1b2e2ec83b2ac3424248cfc0ad5/pkg/storage/types.go)

The v2 OS readback of `cd907557` derives nine memory points and eight adjacent CPU intervals for each guest. Memory retains the native `free --bytes` used and total values with its own read bracket. CPU uses the difference of the first eight aggregate `/proc/stat` counters and subtracts the idle delta for its non-idle numerator. Each interval uses a single guest boot and two local monotonic read brackets. The replay holds on a gap, a changed tick rate, overlapping brackets or decreasing counters. The baseline-to-measured interval is marked separately. These operands cover the sampled portion of the run. The archived `top` estimator and full-window comparison remain open. [Linux counter definitions](https://docs.kernel.org/filesystems/proc.html)

The next hundred-Pod acquisition needs to preserve native or boot-bound producer timestamps for the Kubernetes CPU windows and extend the authenticated OS observations across the declared collection interval. Verify that the observer lead-in encloses the earliest retained producer window. Bind Kata span producers to the observed worker clock. Verify workload and deployment cleanup and replay the exact portable bundle. Keep all four families held until those operands support the declared time and measurement semantics.

The hundred-Pod Kata collector now uses `?raw=true` for each exact-ID Jaeger query. That flag skips adjustment in Jaeger 1.47.0. Portable replay reports `jaeger_query: raw` only after it verifies all 100 requests and responses against the fixed collector command. Historical results with the plain query retain their identity replay. Producer identity and worker boot evidence are still required for clock qualification. [Pinned query handler](https://github.com/jaegertracing/jaeger/blob/ee6cc41ef62ba8f04de8a16431b43b620bdf571c/cmd/query/app/http_handler.go#L423-L459)

## Module Mapping

| Legacy Concern | Rework Surface |
| --- | --- |
| Local QEMU VM infrastructure with CPU pinning and cleanup | `configs/profiles/environment/local-qemu-cpupin-delete-on-exit.yaml` |
| Kata-enabled Kubernetes resource manager | `configs/profiles/software/kube-kata.yaml` |
| Runtime selection | `runtime: kata-qemu` |
| Runtime filesystem | `runtime_filesystem: overlayfs` |
| Synthetic startup workload | `empty_kata` benchmark stage |
| Structured experiment | `configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml` |
| Candidate suite and wrapper scenario | `qemu_kube_kata_empty_startup_parity` |

The YAML keeps the legacy candidate shape: two cloud VMs, 8 cores per VM, 64 GB memory per VM, CPU quota `1.0`, Kubernetes `v1.27.0`, pod deployment mode, `applications_per_worker: 100`, and `sleep_time: 180`.

## Host Prerequisites

The candidate suite requires the normal-user physical-host workflow from `docs/smoke_runner_isolation.md`:

1. the normal user through `sh scripts/test/run_smoke_host.sh`,
2. `/dev/kvm` and nested KVM enabled on the physical host,
3. local QEMU/libvirt and SSH access,
4. enough local capacity for two 8-core / 64 GiB guests plus host overhead,
5. control-plane images, `ansk/empty:empty`, and `jaegertracing/all-in-one:1.47` in the local registry cache,
6. guest containerd/Kata setup through `playbooks/resource_manager/kata_setup.yml`,
7. guest network access to download the Kata static release unless separately cached.

`kata-fc` with `overlayfs` is explicitly excluded. The `kube_kata` verifier rejects that combination and requires `runtime_filesystem: devmapper` for the selected `kata-fc` cases. [Thesis reproduction](#br23-thesis-reproduction)

## Evidence Contract

The row remains a candidate until a retained wrapper run proves all of these:

1. `phase_completed = application` in the test-result summary,
2. experiment lock and state artifacts,
3. Kubernetes cluster readiness,
4. RuntimeClass objects for `kata-qemu`, `kata-fc`, and `runc`,
5. guest `/dev/kvm`, Kata runtime binary, and containerd `kata-qemu` runtime stanza,
6. `empty_kata` application success,
7. runtime CSVs including `*_dataframe.csv`, `*_dataframe_resources.csv`, `*_dataframe_resources_os.csv`, and `*_dataframe_kata.csv`,
8. benchmark metric manifest with `CLOUD OUTPUT` and `KATA OUTPUT`, each with at least 100 rows,
9. teardown proof from the wrapper suite.

Before the VM run, use:

```bash
sh scripts/test/setup_agent_host.sh verify
sh scripts/test/run_smoke_host.sh prime-registry-cache --suite qemu_kube_kata_empty_startup_parity
sh scripts/test/run_smoke_host.sh \
  prime-registry-cache --check-only --suite qemu_kube_kata_empty_startup_parity
sh scripts/test/run_smoke_host.sh \
  check-prereqs --suite qemu_kube_kata_empty_startup_parity
```

Run the candidate only through:

```bash
sh scripts/test/run_smoke_host.sh qemu_kube_kata_empty_startup_parity
```

## Current Status

The structured profile, experiment, suite contract, wrapper scenario, cache mapping, host prerequisite check, Jaeger setup, and artifact contract exist. The matrix row `M2-QEMU-KUBE-KATA-EMPTY` is certified for the exact local-QEMU `kata-qemu` plus `overlayfs` slice by:

```text
docs/release_evidence_qemu_kube_kata_empty_2026-07-09.md
```

Retained wrapper attempts on 2026-07-09 narrowed the remaining blocker:

1. `/mnt/sdc/continuum_smoke/qemu_kube_kata_empty_startup_parity/.continuum/test_results/test_results_2026-07-09_14-16-25.json` failed because the exact 100-pod Kata workload did not reach Running within the original 900-second readiness window.
2. `/mnt/sdc/continuum_smoke/qemu_kube_kata_empty_startup_parity/.continuum/test_results/test_results_2026-07-09_14-55-06.json` used `worker_ready_timeout_seconds: 2400`; the workload reached benchmark completion, but `kube_kata.get_kata_timestamps()` failed to connect to the worker Jaeger API at `192.168.100.3:16686`.
3. `/mnt/sdc/continuum_smoke/qemu_kube_kata_empty_startup_parity/.continuum/test_results/test_results_2026-07-09_19-35-42.json` verified the worker Jaeger API was reachable and collected 171 traces, but the legacy parser still assumed every trace had exactly two `StartVM` spans.
4. `/mnt/sdc/continuum_smoke/qemu_kube_kata_empty_startup_parity/.continuum/test_results/test_results_2026-07-09_20-09-09.json` skipped incomplete Jaeger traces and completed Continuum cleanup, but the retained artifact check rejected `KATA OUTPUT` because only 61 complete rows were available immediately after benchmark output collection.
5. `/mnt/sdc/continuum_smoke/qemu_kube_kata_empty_startup_parity/.continuum/test_results/test_results_2026-07-09_20-46-27.json` added bounded Jaeger trace retries. The run reached 100 complete Kata timestamp rows after five fetches, then failed later in `empty_kata` control-plane output formatting with many rows missing kubelet/application timestamps.
6. `/mnt/sdc/continuum_smoke/qemu_kube_kata_empty_startup_parity/.continuum/test_results/test_results_2026-07-09_21-25-22.json` passed after `empty_kata` preserved partial control-plane metrics while still writing `CLOUD OUTPUT` and Jaeger-derived `KATA OUTPUT` artifacts. The retained benchmark manifest is `/mnt/sdc/continuum_smoke/qemu_kube_kata_empty_startup_parity/.continuum/logs/benchmark/2026-07-09_20_51_51_empty-kata-pod_metrics_manifest.json`.

The certified slice proves host prerequisites, cluster readiness, RuntimeClass installation, guest Kata runtime setup, a working Jaeger query API, the exact 100-pod application path, cleanup, and accepted `CLOUD OUTPUT` and `KATA OUTPUT` benchmark artifacts in the same retained wrapper result.

Jaeger trace support is part of the certification contract. The legacy Kata path used `jaegertracing/all-in-one:1.47` with the query API on TCP `16686`, collector ports `14250`, `14268`, `14269`, Zipkin `9411`, OTLP `4317`/`4318`, agent UDP `6831`/`6832`, and `--query.max-clock-skew-adjustment=20s`. The reviewed rework role now starts that service on each Kata worker from the primed local registry and verifies `http://<worker-ip>:16686/api/services` during the software post hook. The current `kube_kata` code retries Jaeger trace fetches until it sees the expected complete row count or exhausts the bounded retry window.

This candidate does not claim `kata-fc`, devmapper, non-QEMU providers, multi-host physical capacity, Columbo rows, resource-usage sweeps, or every legacy Kata parameter sweep.

## BR23 thesis reproduction

Reproduce the published experiments from Antonios Sklavos's *Exploring the Performance of Kubernetes-Deployed Containers* on local QEMU before merge. The three main runtime configurations are runc, Kata-QEMU/overlayfs and Kata-Firecracker/devmapper. Use the thesis for experiment shapes and archived inputs for unspecified settings. Use one physical host per run as in the thesis and bring any proposed distributed adaptation to review. Record disagreements, especially guest sizing and pinning, before comparing arms. Keep R04 as its exact operational gate and retain the separately agreed one-worker QEMU/devmapper comparison. [Evaluation](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=33) · [Archived configurations](../configuration/experiment_kata)

| Published result | BR23 runs and outputs |
| --- | --- |
| Startup, Figs. 5.1 and 5.6 | Run all three runtime configurations with one, two and four workers. Strong scaling uses 100 pods total, split 100/50/25 per worker. Weak scaling uses 25 pods per worker. Measure from workload submission until the last requested pod reaches Running and verify worker assignments. The four-worker inputs coincide in the archive. Share a run only if the effective configuration and measurement protocol agree. |
| Startup breakdown, Figs. 5.2–5.5 | Produce per-pod timing breakdowns from the two-worker, 100-pod runs for the three main configurations. Add the two-worker Kata-QEMU/devmapper run at 50 pods per worker. Join Kubernetes and applicable runtime trace records to each current pod identity on both workers. Flag missing phases and reject unrelated traces. Retain the previously agreed one-worker Kata-QEMU/devmapper case at 100 pods for the same-hypervisor storage comparison and the same-snapshotter hypervisor comparison. |
| Memory, Tables 5.1 and 7.1 | Use 100 pods on one worker for each of the three main runtime configurations. Regenerate the per-pod footprint estimate and its comparison with runc. Use the published count of 100 where the archive specifies 50. |
| CPU, Figs. 5.8 and 5.9 | For each main runtime, run 60-second stress workloads across one, two and four workers. Strong scaling uses eight pods total, split 8/4/2 per worker. Weak scaling uses eight pods per worker. Start from `b_cpu_micro`, reconcile the two-worker Kata-QEMU CPU allocation difference and share identical one-worker cases when both protocols agree. Plot end-to-end Job duration. Keep the pinned equivalent of the stress image listing in Fig. 5.7. |
| Derived results, Figs. 7.1 and 7.2 | Regenerate startup and CPU duration as percentages of the corresponding runc baseline. Figure 7.1 uses the 100-Pod strong startup cases. All six Figure 7.2 labels match Figure 5.9 weak-scaling ratios at the same worker count, supporting the [catalog pairing](../projects/kata-isolation/cases.json). Record the source cases and calculation behind each fresh plotted value. |
| Reported capacity limit, §5.2 | Attempt the reported single-worker, 1,000-replica setup with a 128-GiB worker when capacity permits, using a disposable allocation and a bounded observation window. Record configured pod slots, background pods, observed Running and Pending counts and scheduler reasons. Document the effect of the run's collector where it can be isolated. The observed limit is the result. Record any capacity constraint that prevents the attempt. |

The [R07 case catalog](../projects/kata-isolation/cases.json) pins the selected archive and maps the study cases to the published outputs. Put figure generation alongside the catalog. Use canonical YAML and the normal CLI to run cases. Let benchmark procedures capture portable per-run data, and have project analysis read those artifacts, validate coverage, and generate the figures, tables and a comparison with the thesis. Pilot the runtimes and largest shapes before the sweep. Record effective placement, physical-core pinning, limits, versions, image digests and trace coverage. Keep failed and incomplete attempts visible, and bring any case that cannot be reproduced to release review with the observed blocker and its effect on the figures. Additional archived runtime and workload combinations remain provenance. [Published comparison](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=46) · [Benchmark and result design](runtime_execution_pipeline.md#br23-benchmark-procedure-and-results)

## BR23 devmapper startup cases

Restore `kata-fc/devmapper` and `kata-qemu/devmapper` for the published cases and the one-worker R07 comparison. The active Kata playbook already installs both shims and registers their RuntimeClasses. Use the historical playbook as a reference for the thin-pool setup removed during role extraction. Provision a separate guest pool for each case with the same role and settings. Configure containerd before workload image pulls and pod launch. Reuse the pool on retries only when its live device mappings match the guest-owned backing files, and fail on an ownership conflict. Restore the pool before containerd starts after a guest reboot. [R07 scope](reproduction_inventory.md#additional-nominated-workflows) · [Historical playbook](https://github.com/atlarge-research/continuum/blob/a9cf8e114e7862dedd8e84599d9ceffaed37bc5d/resource_manager/kube_kata/cloud/install_kata_containers.yml) · [Active Kata playbook](../playbooks/resource_manager/kata_setup.yml)

The canonical software-only precursor admits `kata-qemu` with `runtime_filesystem: devmapper`. It keeps global and ordinary runc overlayfs unchanged and selects devmapper only for the Kata-QEMU handler. An exact root-owned guest receipt binds sparse 20-GiB data and 10-GiB metadata files to the software owner and guest UUID; retries validate their file identities, current loop associations, device-mapper UUID/table and healthy capacity counters without resetting storage. A guest restore unit and containerd `Requires`/`After` plus pre-start validation restore the same backings before startup, including after reboot. Readbacks retain the actual allocated file blocks and filesystem availability; sparse logical lengths do not establish a 30-GiB physical-free requirement. Native tool/module/plugin availability, disk headroom, role repetition and reboot restoration remain to be qualified. The software precursor qualified installation and pool setup. The integrated one-Pod cases qualify workload execution separately.

Start with a one-pod pilot on a fresh QEMU allocation for each variant. Verify nested KVM, worker readiness and pool capacity. Tie each pod's RuntimeClass and startup evidence to the actual VMM process and devmapper-backed sandbox. Repeat the role and check the pool and pod path after a guest reboot. Use a fresh QEMU allocation for each full run. Match the workload image, worker sizing and cache conditions, collect startup milestones for all requested pods, retain Kata-specific traces, and verify teardown. Use runc as the baseline. Compare the two Kata-QEMU runs to assess the storage change and the two devmapper runs to compare the hypervisor configurations with storage held constant. [One-worker QEMU/devmapper input](../configuration/experiment_kata/1_startup_performance/strong_scalability/kata_qemu_devmapper/node_1_kata_qemu_devmapper.cfg) · [Two-worker QEMU/devmapper input](../configuration/experiment_kata/1_startup_performance/strong_scalability/kata_qemu_devmapper/node_2_kata_qemu_devmapper.cfg) · [Upstream Firecracker setup](https://github.com/kata-containers/kata-containers/blob/main/docs/how-to/how-to-use-kata-containers-with-firecracker.md)

## BR23 memory comparison

Run 100 pods per runtime for runc, Kata-QEMU/overlayfs and Kata-Firecracker/devmapper, using one worker in a fresh QEMU allocation per case. Port `mem_usage` to one terminating benchmark procedure for all three configurations, with one workload deployment, a bounded wait for its own pods and cleanup of its own resources. Verify the effective runtime, snapshotter and image digest. Match worker sizing, effective resource requests and limits, cache state and measurement conditions. Check allocatable resources and pod slots after system pods and runtime overhead. [Current memory workload](../application/mem_usage/mem_usage.py) · [Thesis method](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=36)

Sample whole-worker `MemFree` after setup has settled, then sample again using the same window once all 100 owned pods are simultaneously Ready on that worker. Retain the raw readings, observed pod count, timing and any background differences. Report the decrease in free memory per observed pod as a workload footprint estimate that includes runtime effects. Treat fewer than 100 Ready pods as an incomplete run. [Archived 50-pod runc input](../configuration/experiment_kata/3_resource_usage/a_memory/runc.cfg) · [Archived 50-pod Kata input](../configuration/experiment_kata/3_resource_usage/a_memory/kata_qemu_overlayfs.cfg)
