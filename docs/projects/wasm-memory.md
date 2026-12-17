# R12 · Memory Efficient WebAssembly Containers

[Case and figure requirements](../development/reproduction_inventory.md#r12-webassembly-paper) · [Coverage by arm](../rework_kickoff.md#r12-coverage) · [Case catalog](../../projects/wasm-memory/cases.json) · [Inputs and analysis](../../projects/wasm-memory)

## WAMR startup at 400 Pods

The [verified repeat](../rework_kickoff.md#r12-coverage) bound all 400 original applications and verified their exits and process absences. The [earlier failed attempt](../development/rework_release_handoff.md#wamr400-startup-hold) lost access to a process after CRI reported it Running. Its original generation cannot be reconstructed from a later successful Job. Compare the failed command with the repeat before changing the observer. The cause of the disappearance is unconfirmed.

**Inspect offline.** Read [the case](../../projects/wasm-memory/r12-crun-wamr-pods400.yaml) and [collector](../../modules/benchmarks/wasm_memory/runtime.py). Under `benchmark/` in the earlier failed bundle inspect `command-0109.stdin` and `command-0109.stdout`, then `dense-proofs.json`, `dense-concurrency.json` and the cleanup reads indexed in `commands.jsonl`. Follow `execute_dense` → `dense_bind` → `dense_binding` → `dense_capture` and the WAMR native program. Check `startup_bind_limit`, `_STARTUP_GROUPS` and `cleanup_dense`. Run from the repository root.

```sh
python3 -m unittest tests.unit.test_wasm_startup_native tests.unit.test_wasm_memory_runtime
```

- WAMR selects the oldest pending Running containers first. At 400 Pods, groups of 9–24 check the crun executable and mapped `libiwasm.so` in each four-Pod wave before one final task and runtime census. The 1–8 Pod observer checks mappings after its census. Each wave issues at most four concurrent CRI or containerd commands. A process can disappear after CRI inspection on either path. Reject the entire binding on any missing generation or task.
- Exercise short and full batches, out-of-order replies, partial output, timeout, PID reuse, task disappearance, stale boot, changed executable or map, replacement Pod, early completion and incomplete cleanup. Preserve the negative case `test_addon_startup400_holds_cleanup_without_full_native_bindings`. Check terminal and memory paths independently.
- Preserve the 300-second startup Job deadline, 1,024-command ceiling and separate summary and teardown capacity. For all eight arms using `wasm_runtime` at 400, reserve 384 commands and 240 seconds for cleanup. Keep 40 MiB for cleanup and 4 MiB for the startup summary inside the 248 MiB native budget. The portable limit is 256 MiB. Keep evidence of failed batches available.
- **Accept only the initial 400.** Require exact ownership and live attempt-zero bindings, original Start frames, matching terminal logs and exit zero. Prove UID-guarded API and CRI absence, then absence of each original application, pause and shim generation under the same worker boot. Missing bindings keep workload cleanup held even after successful VM teardown. Replay the portable evidence independently. Report peak sampled Running separately from completions. Leave continuous concurrency and calibrated startup timing open until measured.

For a **newly authorized** pilot, use [the host checks](../guides/smoke_runner_isolation.md#canonical-multi-host-admission) and the profiles below. Recheck the shared network, physical capacity, exclusive roots and protected inventory. Do not reuse the previous allocation. The historical failure is evidence for diagnosis only.

```sh
python3 continuum.py projects/wasm-memory/r12-crun-wamr-pods400.yaml --output-dir /absolute/private/results
```

## Profiles and capacity

Use the [ordinary CLI](../guides/configuration_reference.md#file-model) for every case. The [benchmark descriptor](../../modules/benchmarks/wasm_memory/descriptor.py) restricts arms, passes, densities and worker pins. The paper catalog includes cases without maintained YAML. Select only admitted inputs and keep private files outside Git.

1. Supply `wasm-r12-local.yaml` under `~/.continuum/configs/profiles/environment/`. Use fresh QEMU Jammy `guest_release: '22.04'`, `cpu_pin: true`, `delete_on_exit: true`, no netperf or shaping, an admitted bridge, gateway, IP allocation, workspace and consumed tools. Reserve two cloud guests of eight vCPUs and 100 GiB each plus host and backing-image headroom.
2. Use the exact `use.software` profile name under `~/.continuum/configs/profiles/software/`. Assign `kube_kata` to both guests with `runtime: runc`, `runtime_filesystem: overlayfs`, `kube_version: v1.27.0`, `kube_deployment: pod`, `cache_worker: true` and stock `resource_metrics: {kubelet_insecure_tls: true}`. Supply [corrected node artifacts, four instrumented image pins, remaining Kubernetes and Flannel inputs and Metrics Server](kube_kata_on_continuum.md#optional-resource-metrics-for-r04). The runc arm installs neither Kata nor Jaeger.
3. For dense profiles use `pod_capacity: {max_pods: 500, node_cidr_prefix: 22}` inside `kube_kata`. The 110-slot /24 control cannot host 400. Verify Ready nodes, Flannel subnet within `10.244.0.0/16`, worker slots, PodCIDR addresses after gateway and allocations, CPU and memory after current requests and actual available memory. At 400 check free blocks, inodes and Linux task slots, including all relevant cgroup ancestors. For each `wasm_runtime` arm allow at least 16 Linux task slots per Pod (6,400 total). This admission floor cannot establish runtime headroom. Some shim/Wasmer applications exceeded 800 threads in [the 400-Pod pilots](../rework_kickoff.md#r12-coverage). Allow 6 CPUs and 78.125 GiB before background demand for 400 × 15m/200 MiB. Preserve cache isolation.
4. Only runc/Python uses the provider alone. For other arms append one `wasm_runtime` instance over both VMs, with only the records for that arm. Each record contains canonical absolute `path` and exact `sha256`. The [software descriptor](../../modules/software/wasm_runtime/descriptor.py) owns every hash and exact-size exception. Check [guest installation](../../modules/software/wasm_runtime/runtime.py) and [native identities](../../modules/software/wasm_runtime/check_runtime.py) before accepting the handler. Require the selected handler to use overlayfs with no alternate runtime engine, root or base spec. Only a shim may select its pinned runtime path.

### WAMR derivative

Use `wasm-r12-wamr-local` with the following private records. Preserve the installed containerd, default runc, pause image, mirrors, root and state. Add only `crun-wamr` and its owned RuntimeClass. Refuse adoption and competing handlers.

| Key | SHA-256 | Required input |
| --- | --- | --- |
| `crun` | `df652f9185eac00f8875977c0976e491e8c71cf222759b8be5a24d4e5c83eadb` | 3,503,016-byte derivative in `/opt/continuum/wamr-0375d5e169e7` |
| `libiwasm` | `d74d00cdbf76c5f523f97b435d88c772631c34f619446b26102c5620fb262fe6` | Recovered WAMR library. Match the live mapped inode and hash on each application process. |
| `libyajl` | `dd69b14cd9f751d7ef2ee97c19cf7ca02a1ac16c752d4c3d108b709979d2c88e` | 51,528 bytes from amd64 `libyajl2` `2.1.0-3ubuntu0.20.04.1`, package `4851e77ae06f472224e71256a7a458be924acf60936f3018f17ffd5bf9a39005`. Keep original ISC attribution and exact private `lib/libyajl.so.2`. |

The installer snapshot `bd480d8e2415102292a6484f76b6ed17e744d683` plus patch `0375d5e169e7f15cd686300a3a3068f9e52044d189eb0c16060075b2cdae5830` yields `0+candidate.wamr2.1.0.bd480d8e2415.p0375d5e169e7`. Traces found stale glibc thread identity after a raw clone. The affinity query returned `ESRCH` during guard initialization. The derivative initializes, runs and cleans up WAMR on one joined pthread with stack guards intact. The extra stack changes memory behavior. Qualify it separately. Local checks covered traps, malformed input, payload and exit. TERM failed to stop namespace PID 1 within two seconds. KILL succeeded. Verify real cleanup for each run.

Require guest ELF, loader, version and relocation checks without installing packages or falling back to system YAJL. For embedded engines the sole Pod annotation allowance is `module.wasm.image/variant`. Use `compat-smart` on Job template and Pod, forwarded to both workload CID and sandbox SID. Keep `container_annotations` empty. Require `/main.wasm` on WASI and native `/pause`. Reject `run.oci.handler` on either spec. Verify unchanged containerd route and RuntimeClass UID across batches.

## Other runtime identities

Use the [ten-Pod runc control](../../projects/wasm-memory/r12-runc-python-pods010.yaml) or the corresponding case for each arm. The descriptor fixes the public `wasi/wasm` leaf and config. Only the two Python arms can substitute an owner-private `oci-archive:` locator with matching leaf and config. Verify the actual payload. Python 3.9.19 runs `python3 app.py` in `/app` with Hello and Goodbye frames around the hold. The recovered WASI payload identifies Rust 1.77.2 while the paper describes C.

| Arm | Additional selection and evidence |
| --- | --- |
| runc/Python | Verify native Python and pause OCI arguments, process and shim bindings. A configured runc hash and version cannot trace an earlier transient invocation. |
| crun/Python | `crun_python` plus `libyajl`. Recovered dirty `1.15.0.0.0.55-a27ae-dirty` has `+WASM:wamr` but loads no engine here. Verify the annotation-free wrapper. CID and SID `containerd.runc.v1.Options` contain only field 6 `BinaryName` and field 9 `SystemdCgroup=true`. |
| crun/Wasmtime | `crun_wasmtime`, `libwasmtime`, `libyajl`. Require full v23.0.1 CAPI with 26 symbols and the exact license. Reject min and v20 libraries. |
| crun/Wasmer | `crun_wasmer`, `libwasmer`, `libyajl`. Use `wasmer435-env-source-build-PuRQ1RTP` with both ABI and environment patches and full 4.3.5 library, 31 CAPI slots and MIT attribution. Reject superseded `dmtzclGX` and headless variants. |
| crun/WasmEdge | `crun_wasmedge`, `libwasmedge`, `libyajl` from `wasmedge014-source-build-4PyoxS1I` and 0.14.0. Stage `libwasmedge.so.0.1.0` as a regular `libwasmedge.so.0`. Verify all 14 API slots and dependencies including libz, libtinfo and libstdc++. Check absence of `WASMEDGE_PLUGIN_PATH` and `WASMEDGE_WASINN_PRELOAD` in OCI and process environments without retaining environment contents. Preserve the Apache source notice and unresolved binary notice question. |
| Wasmtime, Wasmer and WasmEdge shims | Only `shim_wasmtime`, `shim_wasmer` or `shim_wasmedge` respectively, with corresponding `*-rc` RuntimeClass. Bind the pinned executable to the sandbox and host shim PID and a distinct application task PID. Check pause image and OCI routing separately. The Wasmer artifact reports 4.1.2 / Wasix 0.12.0 and differs from the sibling LFS pointer. WasmEdge SDK 0.13.2 and sys 0.17.5 leave the native version unresolved. |

The [catalog](../../projects/wasm-memory/cases.json) binds the historical `2e1d6ed` branch, three configurations, five procedure/analysis sources, nine LFS objects, four companions and workload pair. LFS returned 404. Matching author-ZIP member hashes recovered input identity. `libiwasm.so` and `crun_exec` are companions. The extra WAMR shim is provenance only. Recover original archives, patch and attribution records from `git show 8373ad2:projects/wasm-memory/README.md` lines 23–51 before changing cohorts. Keep historical equivalence, original build contexts, license closure and redistribution separate.

## Startup evidence

Use verified pre-pull without the historical ten-second cache workload. The maintained Job fixes parallelism and completions, no retries, 60-second hold, requests of 15m CPU and 200 MiB, no limits. This differs from the historical workqueue. Reject existing labelled objects. Bind the atomic create UID, initial Pod UIDs, worker Node UID and boot, attempt-zero sandbox and container, image, live task, shim, PID and start ticks, executable and applicable library mappings. Preserve the first Running container ID while waiting for the other Pods. A Succeeded Pod seen before native binding fails.

Require two complete stdout frames in the original CRI file for each start. The terminal read must show those exact bytes followed by the single completion frame. A Running Pod phase can lag a clean exit. Count the bound container state separately, check the final Job count and verify zero exits. Require a matching UID in the guarded deletion reply before accepting cleanup. During failure recovery, verify absence even if the Job has already gone.

For startup at 10 and 400 Pods, keep `submission.json` with the create command, request digest, Job UID, owner boot and `CLOCK_MONOTONIC_RAW` brackets. The [worker observer](../../modules/benchmarks/wasm_memory/startup_clock.py) starts before submission and stops after the workload attempt. Save its response or error in `startup-clock.json` after guarded cleanup. A failed observer leaves timing on hold. Preserve the workload outcome separately. Use the first stdout Hello for each original application and include the uncertainty of both clocks and any undisplayed fractional digits.

For dense startup preserve `submission.json`, `dense-capacity.json`, `dense-concurrency.json` snapshots, the `dense-proofs.json` batch index, `completed.json` and `cleanup.json`. At 400 add `dense-worker-headroom.json`. Check the exact union. Use small Job polls after binding, then a fresh full Pod snapshot. The 100-Pod run records owner brackets only. Dense startup supplies no loaded-memory measurement.

At 100 Pods, [crun/WasmEdge](../../projects/wasm-memory/r12-crun-wasmedge-pods100.yaml) and [shim/WasmEdge](../../projects/wasm-memory/r12-shim-wasmedge-pods100.yaml) check the oldest Running applications first. Within each batch of up to eight, crun checks mapped libraries after each four-Pod wave. The shim observer joins each application and host shim to its sandbox by PID, start ticks, executable and namespace before reading the initial logs. Keep the 15-second, 1 MiB decoded batch limit and 32 MiB native budget.

At 100 Pods, all three shim arms and crun with Python, Wasmtime, Wasmer or WasmEdge require complete native bindings before cleanup can pass. On a partial run, verify removal of the owned Job, Pods and containers and check each captured process generation. Missing bindings keep workload cleanup unverified even if VM teardown succeeds.

At 400 Pods, all nine arms admit groups of 9–24 for live startup bindings. They share a final task census across four-Pod waves. [crun/Wasmer](../../projects/wasm-memory/r12-crun-wasmer-pods400.yaml) and [crun/WasmEdge](../../projects/wasm-memory/r12-crun-wasmedge-pods400.yaml) use these waves even in batches of eight or fewer. Check the configured crun wrapper in both tasks’ saved options, exact OCI arguments and hold, and each live application’s executable and mapped library before the census.

At 400 Pods the [Wasmtime](../../projects/wasm-memory/r12-shim-wasmtime-pods400.yaml), [Wasmer](../../projects/wasm-memory/r12-shim-wasmer-pods400.yaml) and [WasmEdge](../../projects/wasm-memory/r12-shim-wasmedge-pods400.yaml) shims share executable reads even in short batches. Check the original application’s cgroup, the exact shim arguments and both PID namespaces before reading logs. The sandbox task shares the host shim generation. Verify two distinct process generations per Pod.

For shim/Wasmer at 400 Pods, the first read can precede application output. Keep the original `0.log` open. Wait only for an empty file or one complete stdout Hello frame to grow. All Pods in the batch share the remaining 15- or 30-second budget, reserving one second for final checks. Reject rotation, a changed prefix or malformed frames. On expiry preserve the final read and require both frames for success.

[crun/Python](../../projects/wasm-memory/r12-crun-python-pods400.yaml) has three process generations per Pod. At 400 Pods, each binding checks RuntimeClass separately and launches one worker command as the guest login user. The worker uses guest `sudo -n` to read the wrapper and hash the binary. Only after both match does it run crun’s version check, then `ldd -r`, as the unprivileged user. The owner verifies the original arguments, streams and status against each probe and ties the replies to the binding output hash. These checks do not trace a transient crun invocation.

Reusing a file digest within a batch requires the same open device/inode, size, mode, modification and change times. Keep at most four descriptors and verify full hashes again before closing. Only the 9–24 Pod groups allow 30 seconds, 3 MiB decoded native output and 8 MiB stdout for that exact worker command. Preserve Python process reads, configured runc checks and separate clock brackets. Terminal and dense memory batches still cover at most eight.

When native capture fails, check `commands.jsonl` for the remote arguments, effective timeout, failure and a null return code. Check the same command number for the request and any partial streams. Storage or size limits can prevent individual receipts. A missing reply leaves the binding unverified. Check the primary failure, workload cleanup and VM teardown separately.

## Memory windows and replay

Use the separate `pass: memory` cases with `sleep_time: 6000` and **no container requests**. The admission allowances still protect capacity. Require all initial Pods Running at checkpoints, exact native bindings before and after the loaded phase, bounded Job checks and deliberate UID-guarded deletion. Zero natural completions is expected. Verify sandbox and process absence. At 100 and 400 the Job deadlines are 480 and 900 seconds respectively. At 400 allow fifty eight-Pod batches per pass. Python reserves 256 commands and 180 seconds for cleanup. WAMR uses the larger reserve above.

- **Stock.** Acquire idle for 80 seconds with five-second waits and loaded for 110 seconds with seven-second waits. Retain Metrics API quantities, timestamps and producer windows alongside worker `free --bytes` and `/proc/meminfo`, wall and monotonic brackets, Node UID, boot and name-to-Pod UID mapping. Enforce acquisition and cleanup reserves. The ten-Pod path permits at most sixteen attempts per phase and protects 240 of 512 commands on load. Reject regression, stale-only sources and changed identity. Quarantine every conflicting timestamp group.
- **Private producer.** Select the exact reviewed Metrics Server archive. Use `resource_metrics.r12_selection_capture` for ten Python Pods, `r12_dense_selection_capture` for 100 and `r12_dense_400_selection_capture` for 400 Python or WAMR Pods. Verify scope against [metrics.py](../../modules/software/kube_kata/metrics.py). Dense private repetitions extend load to 160 seconds and at most 19 attempts. Keep the earlier inadequate 110-second result held. Preserve growing writer prefixes before idle and after recheck. At 100, mounted reads are capped at 4 MiB within 12 MiB of producer evidence. At 400 the 16 MiB writer admits 64 decoder bodies up to 512 KiB each and 8,192 selections. Two reads share 40 MiB. A terminal cap marker holds producer qualification.
- **Require matched intervals.** Verify both Linux reads and the full uncertainty intervals of every selected source within the same attempt and phase. Require at least two distinct jointly enclosed advancing timestamps per applicable source. Repeated API responses may share a producer point. API aggregate responses cannot by themselves identify individual scrapes. Metrics Server can use a request-start clock or a container-start point with zero cumulative CPU. [Development coverage and holds](../development/rework_release_handoff.md#r12-memory-and-figures)

Run the following Python APIs offline under [`modules.benchmarks.wasm_memory`](../../modules/benchmarks/wasm_memory/) on a preserved portable result.

| Reader | What to verify |
| --- | --- |
| `memory_clock.replay(directory, phase)` | For ten Pods use `baseline` and `loaded`. Check worker clock observer, boot, owner RAW brackets, encoded uncertainty, both Linux reads and provisional exclusions. The 110-second loaded interval requires an owner span of at least 109 seconds. |
| `memory_membership.replay(directory)` | For ten Pods verify idle creation fence, loaded Job and Pod watches from exact list versions, zero restarts, live tails followed by UID-matched deletions and separate cleanup. Reject expired history, missing tails and substitutions. |
| `dense_memory_replay.replay(directory)` | At 100/400 check native batches, unchanged CRI creation times, API scope and sampled Job/Linux boundaries. Use `allow_private_400=True` for the private 400 archive. |
| `producer_replay.replay(directory)` or `dense_producer_replay.replay(directory)` | Use the first for ten, second for dense private results. Check the installed producer, kubelet route, decoder inputs, quantities and `distinct_joint_points`. With `include_operands=True` only `discrete_windows_matched` adds `operands`. Default and held reports omit the list. |

Each qualifying attempt exports whole-worker Linux and Kubernetes rows, plus one Kubernetes row per measured container under load. Preserve the 32 MiB compact bound, original `free` layout and meminfo kB, quantities, clocks, hashes, source references and enclosing report with the bundle. This is discrete evidence. Establish continuous membership, clock provenance and scientific comparability independently.

## Historical CSV analysis

[analysis.py](../../projects/wasm-memory/analysis.py) is a pure Python API. `load_catalog(mapping)` checks identity. `analyze_run(catalog, case_id, sources, evidence)` consumes caller-supplied bytes and proof references. `analyze_matrix(catalog, runs)` compares all 27 cases for one pass and repetition. Supply `name`, `role` (`legacy-kubernetes` or `legacy-free`), `raw`, `bytes` and `sha256` for each source. Preserve actual rows, timestamps and units. Supply invocation, source, arm, worker, boot, Job, placements, clocks, coverage and exact Pod/container bindings independently.

The Kubernetes collector stripped units and converted Gi with 1000. Interpret explicit Mi/Gi as binary only when present. Leave bare values and the historical Linux KB scale unresolved. Both collectors slept for elapsed work instead of the remaining interval. Preserve observed cadence. Reject malformed, nonmonotonic or out-of-window-only sources. Samples on either side cannot fill a gap. The limits are 32 buffers, 16 MiB total with evidence, 1 MiB per line, 100,000 rows and 16 MiB annotated output. Keep originals if annotations overflow.

`raw_consistent`, `evidence_consistent` and `matrix_consistent` describe internal checks only. Historical producer and authenticity holds survive them. Record repetitions, exclusions and aggregation rules prospectively. Rebuild Figures 3–10 from qualified new measurements and escalate blocked arms or densities.
