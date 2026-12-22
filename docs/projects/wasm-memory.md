# R12 · Memory Efficient WebAssembly Containers

[Case and figure requirements](../development/reproduction_inventory.md#r12-webassembly-paper) · [Coverage by arm](../rework_kickoff.md#r12-coverage) · [Case catalog](../../projects/wasm-memory/cases.json) · [Inputs and analysis](../../projects/wasm-memory)

The [paper, Tables I–II and Section V](https://atlarge-research.com/pdfs/mjansen-wasm-2025.pdf#page=4) compares nine runtime configurations with one container per Pod. Use Kubernetes Metrics Server and Linux `free` for memory and report startup separately. The [archived inputs](https://github.com/atlarge-research/continuum/tree/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/configuration/wasm) cover 10, 100 and 400 Pods. See [running and reporting the comparison](#running-and-reporting-figures-310) for coverage and limits.

## WAMR startup at 400 Pods

The [verified repeat](../rework_kickoff.md#r12-coverage) bound all 400 original applications and verified their exits and process absences. The [earlier failed attempt](../development/rework_release_handoff.md#wamr400-startup-hold) lost access to a process after CRI reported it Running. Its original generation cannot be reconstructed from a later successful Job. Compare the failed command with the repeat before changing the observer. The cause of the disappearance is unconfirmed.

**Inspect offline.** Read [the case](../../projects/wasm-memory/r12-crun-wamr-pods400.yaml) and [collector](../../modules/benchmarks/wasm_memory/runtime.py). Under `benchmark/` in the earlier failed bundle inspect `command-0109.stdin` and `command-0109.stdout`, then `dense-proofs.json`, `dense-concurrency.json` and the cleanup reads indexed in `commands.jsonl`. Follow `execute_dense` → `dense_bind` → `dense_binding` → `dense_capture` and the WAMR native program. Check `startup_bind_limit`, `_STARTUP_GROUPS` and `cleanup_dense`. Run from the repository root.

```sh
python3 -m unittest discover -s tests/unit -t . -p 'test_wasm*.py'
```

- WAMR selects the oldest pending Running containers first. At 400 Pods, groups of 9–24 check the crun executable and mapped `libiwasm.so` in each four-Pod wave before one final task and runtime census. The 1–8 Pod observer checks mappings after its census. Each wave issues at most four concurrent CRI or containerd commands. A process can disappear after CRI inspection on either path. Reject the entire binding on any missing generation or task.
- Exercise short and full batches, out-of-order replies, partial output, timeout, PID reuse, task disappearance, stale boot, changed executable or map, replacement Pod, early completion and incomplete cleanup. Preserve the negative case `test_startup400_holds_cleanup_without_full_native_bindings`. Check terminal and memory paths independently.
- Preserve the 300-second startup Job deadline, 1,024-command ceiling and separate summary and teardown capacity. For all eight arms using `wasm_runtime` at 400, reserve 384 commands and 240 seconds for cleanup. Keep 40 MiB for cleanup and 4 MiB for the startup summary inside the 248 MiB native budget. The portable limit is 256 MiB. Keep evidence of failed batches available.
- **Accept only the initial 400.** Require exact ownership and live attempt-zero bindings, original Start frames, matching terminal logs and exit zero. Prove UID-guarded API and CRI absence, then absence of each original application, pause and shim generation under the same worker boot. Missing bindings keep workload cleanup held even after successful VM teardown. Replay the portable evidence independently. Report peak sampled Running separately from completions. Startup records do not show simultaneous occupancy for a memory measurement.

For a new run, use [the host checks](../guides/smoke_runner_isolation.md#canonical-multi-host-admission) and the profiles below. Recheck the shared network, physical capacity, exclusive roots and protected inventory. Do not reuse the previous allocation. The historical failure is evidence for diagnosis only.

```sh
python3 continuum.py projects/wasm-memory/r12-crun-wamr-pods400.yaml --output-dir /absolute/private/results
```

## Profiles and capacity

Use the [ordinary CLI](../guides/configuration_reference.md#file-model) for every case. The [benchmark descriptor](../../modules/benchmarks/wasm_memory/descriptor.py) restricts arms, passes, densities and worker pins. The paper catalog includes cases without maintained YAML. Select only admitted inputs and keep private files outside Git.

1. Supply `wasm-r12-local.yaml` under `~/.continuum/configs/profiles/environment/`. Use fresh QEMU Jammy `guest_release: '22.04'`, `cpu_pin: true`, `delete_on_exit: true`, no netperf or shaping, an admitted bridge, gateway, IP allocation, workspace and consumed tools. Reserve two cloud guests of eight vCPUs and 100 GiB each plus host and backing-image headroom.
2. Use the exact `use.software` profile name under `~/.continuum/configs/profiles/software/`. Assign `kube_kata` to both guests with `runtime: runc`, `runtime_filesystem: overlayfs`, `kube_version: v1.27.0`, `kube_deployment: pod`, `cache_worker: true` and stock `resource_metrics: {kubelet_insecure_tls: true}`. Supply [corrected node artifacts, four instrumented image pins, remaining Kubernetes and Flannel inputs and Metrics Server](kube_kata_on_continuum.md#optional-resource-metrics-for-r04). The runc arm installs neither Kata nor Jaeger.
3. For dense profiles use `pod_capacity: {max_pods: 500, node_cidr_prefix: 22}` inside `kube_kata`. The 110-slot /24 control cannot host 400. Verify Ready nodes, Flannel subnet within `10.244.0.0/16`, worker slots, PodCIDR addresses after gateway and allocations, CPU and memory after current requests and actual available memory. At 400 check free blocks, inodes and Linux task slots, including all relevant cgroup ancestors. For each `wasm_runtime` arm allow at least 16 Linux task slots per Pod (6,400 total). This admission floor cannot establish runtime headroom. Some shim/Wasmer applications exceeded 800 threads in [the 400-Pod pilots](../rework_kickoff.md#r12-coverage). Allow 6 CPUs and 78.125 GiB before background demand for 400 × 15m/200 MiB. Preserve cache isolation.
4. Only runc/Python uses the provider alone. For other arms append one `wasm_runtime` instance over both VMs, with only the records for that arm. Each record contains canonical absolute `path` and exact `sha256`. The [software descriptor](../../modules/software/wasm_runtime/descriptor.py) owns every hash and exact-size exception. Check [guest installation](../../modules/software/wasm_runtime/runtime.py) and [native identities](../../modules/software/wasm_runtime/check_runtime.py) before accepting the handler. Require the selected handler to use overlayfs with no alternate runtime engine, root or base spec. Only a shim may select its pinned runtime path.

### Rebuild embedded crun

Use only the four [pinned crun builds](../../modules/software/wasm_runtime/descriptor.py). Each looks for additional handlers under its guest installation prefix in `lib/crun/handlers`. The [guest installer](../../modules/software/wasm_runtime/check_runtime.py) checks for an unused prefix below trusted root-owned directories before any native probe. For the separate recovered crun/Python control it also requires `/usr/local/lib/crun/handlers` to be absent below trusted ancestors. Symlinks, non-root ownership or group or other write access on existing parents block installation. Start with a clean guest.

Collect the 20 local files named in [inputs.json](../../projects/wasm-memory/crun/inputs.json) under `$inputs` from the listed sources or an approved archive. Use regular files with the listed names, even where the release asset has a different name. The builder rejects symlinks. The [build script](../../projects/wasm-memory/crun/build.py) verifies sizes and hashes, extracts build inputs from six packages without installing them and applies the five pinned handler patches, including both Wasmer patches in order. The patches modify `src/libcrun/handlers` from crun, copyright 2017–2021 Giuseppe Scrivano, under [LGPL 2.1 or later](../../projects/wasm-memory/crun/COPYING.libcrun). Keep the upstream notices. No distribution or binary license clearance is implied.

Use a separate Linux amd64 build environment with Python 3.12 and the repository requirements. The local reconstruction used Ubuntu 20.04, GCC `9.4.0-1ubuntu1~20.04.2`, binutils `2.34-6ubuntu1.11`, libc6-dev `2.31-0ubuntu9.18`, linux-libc-dev `5.4.0-216.236`, libseccomp-dev `2.5.1-1ubuntu1~20.04.2`, Autoconf 2.69, Automake 1.16.1, Libtool 2.4.6, GNU Make 4.2.1, pkg-config 0.29.1, Git, GNU patch, dpkg-deb and system Python 3.8.10. This build environment is separate from the 22.04 guest.

```sh
umask 077
private=$(mktemp -d)
PYTHONPATH=. python3 projects/wasm-memory/crun/build.py --inputs "$inputs" --output "$private/bin"
```

All inputs are local. Use the resulting files `crun-wamr`, `crun-wasmtime`, `crun-wasmer` and `crun-wasmedge` as the executable records in the corresponding software profiles. Set each `sha256` to the verified [guest pin](../../modules/software/wasm_runtime/check_runtime.py). The builder withholds all four if any output differs. Keep the matching engine and YAJL libraries and their notices separately. Toolchain changes can affect binary identity. Reproduce the pinned bytes before running a case.

**Earlier results.** The previous four executables looked for handlers under temporary build paths in the guest. The wrapper did not control that search. Use revision `830d9302c0bb761367ad2453f270c68d41b21abe` only for offline replay of this cohort. Preserve its original profiles, hashes and measurements separately. The current profiles reject those executables.

### WAMR derivative

Supply these private records in `wasm-r12-wamr-local`. Preserve the installed containerd, default runc, pause image, mirrors, root and state. Add only `crun-wamr` and its owned RuntimeClass. Refuse adoption and competing handlers.

| Key | SHA-256 | Required input |
| --- | --- | --- |
| `crun` | `c5d174c56019c73ba32dfedb6b7d6219ac7fdaeefa35f89fd8d43c7cc0c4e3ae` | 3,501,848-byte derivative in `/opt/continuum/wamr-0375d5e169e7` |
| `libiwasm` | `d74d00cdbf76c5f523f97b435d88c772631c34f619446b26102c5620fb262fe6` | Recovered WAMR library. Match the live mapped inode and hash on each application process. |
| `libyajl` | `dd69b14cd9f751d7ef2ee97c19cf7ca02a1ac16c752d4c3d108b709979d2c88e` | 51,528 bytes from amd64 `libyajl2` `2.1.0-3ubuntu0.20.04.1`, package `4851e77ae06f472224e71256a7a458be924acf60936f3018f17ffd5bf9a39005`. Keep original ISC attribution and exact private `lib/libyajl.so.2`. |

The installer snapshot `bd480d8e2415102292a6484f76b6ed17e744d683` plus patch `0375d5e169e7f15cd686300a3a3068f9e52044d189eb0c16060075b2cdae5830` yields `0+candidate.wamr2.1.0.bd480d8e2415.p0375d5e169e7`. Traces found stale glibc thread identity after a raw clone. The affinity query returned `ESRCH` during guard initialization. The derivative initializes, runs and cleans up WAMR on one joined pthread with stack guards intact. The extra stack changes memory behavior. Qualify it separately. Earlier local checks on the previous build covered traps, malformed input, payload and exit. TERM failed to stop namespace PID 1 within two seconds. KILL succeeded. Verify real cleanup for each run.

Require guest ELF, loader, version and relocation checks without installing packages or falling back to system YAJL. For embedded engines the sole Pod annotation allowance is `module.wasm.image/variant`. Use `compat-smart` on Job template and Pod, forwarded to both workload CID and sandbox SID. Keep `container_annotations` empty. Require `/main.wasm` on WASI and native `/pause`. Reject `run.oci.handler` on either spec. Verify unchanged containerd route and RuntimeClass UID across batches.

## Other runtime identities

Use the [ten-Pod runc control](../../projects/wasm-memory/r12-runc-python-pods010.yaml) or the corresponding case for each arm. The descriptor fixes the public `wasi/wasm` leaf and config. Only the two Python arms can substitute an owner-private `oci-archive:` locator with matching leaf and config. Verify the actual payload. Python 3.9.19 runs `python3 app.py` in `/app` with Hello and Goodbye frames around the hold. The recovered WASI payload identifies Rust 1.77.2 while the paper describes C.

For both ten-Pod passes, match the effective runtime handler in both CRI sandbox records. Check the sandbox creation, application creation and application start times in order. The application must still be running with no finish time. Verify the exact OCI arguments and working directories, configured hold and runtime options for each task. Keep the same process generations and CRI timestamps across the two memory bindings. Cleanup must account for 30 distinct process generations for runc and crun, or 20 for a Wasm shim that shares its PID with the sandbox task.

| Arm | Additional selection and evidence |
| --- | --- |
| runc/Python | Verify native Python and pause OCI arguments, process and shim bindings. A configured runc hash and version cannot trace an earlier transient invocation. |
| crun/Python | `crun_python` plus `libyajl`. Recovered dirty `1.15.0.0.0.55-a27ae-dirty` has `+WASM:wamr` but loads no engine here. Verify the annotation-free wrapper. CID and SID `containerd.runc.v1.Options` contain only field 6 `BinaryName` and field 9 `SystemdCgroup=true`. |
| crun/Wasmtime | `crun_wasmtime`, `libwasmtime`, `libyajl`. Require full v23.0.1 CAPI with 26 symbols and the exact license. Reject min and v20 libraries. |
| crun/Wasmer | `crun_wasmer`, `libwasmer`, `libyajl`. Use both ABI and environment patches and the full 4.3.5 library with all 31 CAPI slots and MIT attribution. Reject headless variants. |
| crun/WasmEdge | `crun_wasmedge`, `libwasmedge`, `libyajl` with the 0.14.0 library. Stage `libwasmedge.so.0.1.0` as a regular `libwasmedge.so.0`. Verify all 14 API slots and dependencies including libz, libtinfo and libstdc++. Check absence of `WASMEDGE_PLUGIN_PATH` and `WASMEDGE_WASINN_PRELOAD` in OCI and process environments without retaining environment contents. Preserve the Apache source notice and unresolved binary notice question. |
| Wasmtime, Wasmer and WasmEdge shims | Only `shim_wasmtime`, `shim_wasmer` or `shim_wasmedge` respectively, with corresponding `*-rc` RuntimeClass. Bind the pinned executable to the sandbox and host shim PID and a distinct application task PID. Check pause image and OCI routing separately. The Wasmer artifact reports 4.1.2 / Wasix 0.12.0 and differs from the sibling LFS pointer. WasmEdge SDK 0.13.2 and sys 0.17.5 leave the native version unresolved. |

The [catalog](../../projects/wasm-memory/cases.json) binds the historical `2e1d6ed` branch, three configurations, five procedure/analysis sources, nine LFS objects, four companions and workload pair. LFS returned 404. Matching author-ZIP member hashes recovered input identity. `libiwasm.so` and `crun_exec` are companions. The extra WAMR shim is provenance only. Recover original archives, patch and attribution records from `git show 8373ad2:projects/wasm-memory/README.md` lines 23–51 before changing cohorts. Keep historical equivalence, original build contexts, license closure and redistribution separate.

## Startup evidence

Use verified pre-pull without the historical ten-second cache workload. The maintained Job fixes parallelism and completions, `backoffLimit: 0`, `restartPolicy: Never`, a 60-second hold and requests of 15m CPU and 200 MiB without limits. Kubelet can still retry sandbox creation. This differs from the historical workqueue. Reject existing labelled objects. Bind the atomic create UID, initial Pod UIDs, worker Node UID and boot, attempt-zero sandbox and container, image, live task, shim, PID and start ticks, executable and applicable library mappings. Preserve the first Running container ID while waiting for the other Pods. A Succeeded Pod seen before native binding fails.

Require two complete stdout frames in the original CRI file for each start. The terminal read must show those exact bytes followed by the single completion frame. A Running Pod phase can lag a clean exit. Count the bound container state separately, check the final Job count and verify zero exits. Require a matching UID in the guarded deletion reply before accepting cleanup. During failure recovery, verify absence even if the Job has already gone.

For startup at 10 and 400 Pods, keep `submission.json` with the create command, request digest, Job UID, owner boot and `CLOCK_MONOTONIC_RAW` brackets. The [worker observer](../../modules/benchmarks/wasm_memory/startup_clock.py) starts before submission and stops after the workload attempt. Save its response or error in `startup-clock.json` after guarded cleanup. A failed observer leaves timing on hold. Preserve the workload outcome separately. Use the first stdout Hello for each original application and include the uncertainty of both clocks and any undisplayed fractional digits.

For dense startup preserve `submission.json`, `dense-capacity.json`, `dense-concurrency.json` snapshots, the `dense-proofs.json` batch index, `completed.json` and `cleanup.json`. At 400 add `dense-worker-headroom.json`. Check the exact union. Use small Job polls after binding, then a fresh full Pod snapshot. The 100-Pod run records owner brackets only. Dense startup supplies no loaded-memory measurement.

Run `from modules.benchmarks.wasm_memory import replay` and call [`replay.startup(directory)`](../../modules/benchmarks/wasm_memory/replay.py) on the complete portable result. It recomputes the lock and plan, reconstructs the native commands and checks their saved inputs, replies, start and completion records and cleanup without starting a workload. A missing required role or a failed native check yields `held`. For `startup_verified`, inspect `holds` separately. Use `startup_interval_ns` only when both bounds are present and there are no holds. The 100-Pod control has no startup interval. Neither peak count establishes continuous concurrency.

Use the [startup reader](../../projects/wasm-memory/startup_results.py) from the repository root with complete portable result directories. For Figure 8 supply all nine arms at ten Pods. For Figure 9 supply at least the eight required arms at 400 Pods. Only shim/Wasmer at 400 may be missing.

Use `pod_capacity: {max_pods: 500, node_cidr_prefix: 22}` at both densities. Keep the same host, common software and guest builds for a comparison. The reader checks these identities. To inspect one input use `runpy.run_path("projects/wasm-memory/startup_results.py")["read_case"](directory)` after importing `runpy`.

In Bash, put the selected directories for one density in the array `runs`. Set `output` to a new directory outside the results. Run the command once per density with separate output paths.

```bash
PYTHONPATH=. python3 projects/wasm-memory/startup_results.py --output-dir "$output" "${runs[@]}"
```

Keep `analysis.json` with `figure-8.pdf` or `figure-9.pdf`. Labels round the bounds outward to milliseconds. The JSON retains exact nanoseconds. A missing measurement has no mark. Supplying a held run fails the comparison.

The reader rebuilds the saved lock from the catalog experiment and recorded profiles. It also accepts the deterministic rendering with sibling `environment.yaml` and `software.yaml` profiles and the Python controls’ local OCI archive with the same pinned content. Match the QEMU host identity from the invocation receipt, common software from the lock and guest builds from the final Ready Node list. Require distinct runs, workspaces, guests, boots and Node UIDs. Check physical placement and teardown separately. Startup timing cannot establish continuous occupancy.

At 100 Pods, [crun/WasmEdge](../../projects/wasm-memory/r12-crun-wasmedge-pods100.yaml) and [shim/WasmEdge](../../projects/wasm-memory/r12-shim-wasmedge-pods100.yaml) check the oldest Running applications first. Within each batch of up to eight, crun checks mapped libraries after each four-Pod wave. The shim observer joins each application and host shim to its sandbox by PID, start ticks, executable and namespace before reading the initial logs. Keep the 15-second, 1 MiB decoded batch limit and 32 MiB native budget.

At 100 and 400 Pods, require complete native bindings before cleanup can pass. On a partial run, verify removal of the owned Job, Pods and sandboxes and check each captured process generation. A missing binding leaves workload cleanup unverified even if VM teardown succeeds.

At 400 Pods, all nine arms admit groups of 9–24 for live startup bindings. They share a final task census across four-Pod waves. [crun/Wasmer](../../projects/wasm-memory/r12-crun-wasmer-pods400.yaml) and [crun/WasmEdge](../../projects/wasm-memory/r12-crun-wasmedge-pods400.yaml) use these waves even in batches of eight or fewer. Check the configured crun wrapper in both tasks’ saved options, exact OCI arguments and hold, and each live application’s executable and mapped library before the census.

At 400 Pods the [Wasmtime](../../projects/wasm-memory/r12-shim-wasmtime-pods400.yaml), [Wasmer](../../projects/wasm-memory/r12-shim-wasmer-pods400.yaml) and [WasmEdge](../../projects/wasm-memory/r12-shim-wasmedge-pods400.yaml) shims share executable reads even in short batches. Check the original application’s cgroup, the exact shim arguments and both PID namespaces before reading logs. The sandbox task shares the host shim generation. Verify two distinct process generations per Pod.

For shim/Wasmer startup at 400 Pods and the initial memory binding at 100 Pods, the first read can precede application output. Keep the original `0.log` open. Wait only for an empty file or one complete stdout Hello frame to grow. All Pods in the batch share the remaining 15- or 30-second budget, reserving one second for final checks. Reject rotation, a changed prefix or malformed frames. On expiry preserve the final read and require both frames for success. For memory the eight-Pod batch gets 15 seconds. After the loaded phase require both original frames immediately in the same file.

[crun/Python](../../projects/wasm-memory/r12-crun-python-pods400.yaml) has three process generations per Pod. At 400 Pods, each binding checks RuntimeClass separately and launches one worker command as the guest login user. The worker uses guest `sudo -n` to read the wrapper and hash the binary. Only after both match does it run crun’s version check, then `ldd -r`, as the unprivileged user. The owner verifies the original arguments, streams and status against each probe and ties the replies to the binding output hash. These checks do not trace a transient crun invocation.

Reusing a file digest within a batch requires the same open device/inode, size, mode, modification and change times. Keep at most four descriptors and verify full hashes again before closing. Only the 9–24 Pod groups allow 30 seconds, 3 MiB decoded native output and 8 MiB stdout for that exact worker command. Preserve Python process reads, configured runc checks and separate clock brackets. Terminal and dense memory batches still cover at most eight.

When native capture fails, check `commands.jsonl` for the remote arguments, effective timeout, failure and a null return code. Check the same command number for the request and any partial streams. Storage or size limits can prevent individual receipts. A missing reply leaves the binding unverified. Check the primary failure, workload cleanup and VM teardown separately.

## Memory windows and replay

Use `projects/wasm-memory/r12-<arm>-memory-pods<density>.yaml` with the same software profile and pinned worker image as for startup. All nine arms admit `010` and `100`. At `400` the [descriptor](../../modules/benchmarks/wasm_memory/descriptor.py) excludes shim/Wasmer. Observe the separate [deployment restrictions](#profiles-and-capacity) for embedded crun at every density. Use `resource_metrics: {kubelet_insecure_tls: true}` for stock. Keep both Nodes Ready with the same UID and boot at every dense memory check. Require 500 allocatable Pod slots and one IPv4 `/22` on the worker.

Use the separate `pass: memory` cases with `sleep_time: 6000` and **no container requests**. The admission allowances still protect capacity. Require all initial Pods Running at checkpoints, exact native bindings before and after the loaded phase, bounded Job checks and deliberate UID-guarded deletion. Zero natural completions is expected. Verify API deletion, sandbox absence and absence of each recorded process generation. Also check the worker container inventory at ten and 100 Pods, and at 400 except for runc/Python. Require distinct log files across batches and the same files and initial frames on recheck. If a second binding changes, retain the first one for cleanup and check both sets of known processes. Check for late sandboxes under the owned Job name even when their UIDs are new. At 100 and 400 the Job deadlines are 480 and 900 seconds respectively. At 100 use twelve batches of eight and one of four per pass. At 400 use fifty batches of eight. At that density runc/Python reserves 256 commands and 180 seconds for cleanup. The other admitted arms reserve 384 commands and 240 seconds.

| Phase | Pods | Source | Duration | Wait between attempts | Attempt cap |
| --- | --- | --- | ---: | ---: | ---: |
| Idle | All | Both | 80 s | 5 s | 16 |
| Loaded | 10 | Both | 150 s | 11 s | 12 |
| Loaded | 100, 400 | Both | 160 s | 7 s | 19 |

Waits start after an attempt finishes. Command time can reduce the number of attempts. Each sampling attempt needs at least five seconds left to start and has a 12-second deadline capped by the phase end. Replay checks the earliest possible start after mandatory waits, including a recorded reserve stop. Allow time for the Node read after retries and for the final loaded checkpoint before both deadlines. A late closing timestamp cannot extend the nominal phase duration.

- **Acquisition.** Retain Metrics API quantities, timestamps and windows alongside worker `free --bytes` and `/proc/meminfo`, timing brackets, boot and Node and Pod identities. Reserve time for readiness, both runtime checks and cleanup. At ten and 100 Pods protect 240 of 512 commands on load. At 100 reserve 150 seconds for the second binding and 30 seconds to close the phase. At 400 reserve 360 seconds and 30 seconds respectively.
- **Worker readiness.** At 100 Pods on every arm, wait up to 45 seconds for the named worker to appear in NodeMetrics before starting the idle clock. At ten and 400 Pods this check applies only to admitted arms other than crun/WAMR and runc/Python. Retry a missing worker every three seconds within this wait and every second within each idle attempt. Discard the readiness value from the measurements. Presence alone gives no freshness guarantee.
- **Cleanup.** Poll cleanup immediately after deletion. For all arms retry every five seconds at ten Pods and every twelve seconds at 100 Pods. At 100 keep all retries within the original 120 seconds, including cleanup after an exception. Require the `native_absence` references in `cleanup.json` and the matching container inventory command for every new 100-Pod run. Earlier 100-Pod runc/Python and crun/WAMR runs lacking both skipped the worker wait and used half-second cleanup retries. Replay requires the full command sequence to match the recorded schedule. At ten Pods the two loaded watches need more than 16 seconds left within the 120-second deadline. Otherwise membership stays on hold.
- **Metric conflicts.** Reject regression, stale-only sources and changed identity. During loaded sampling on the seven arms other than crun/WAMR and runc/Python, quarantine every attempt in a conflicting timestamp group. Hold any baseline conflict and any conflict on runc/Python or crun/WAMR.
- **400 Pods.** Poll the compact list of Running Pod names at most 96 times before verifying the full list. Protect 160 of the 640 pre-cleanup commands for phase close and rechecking the bindings on the six arms with the worker wait. On crun/WAMR protect 64 of 640 and on runc/Python 64 of 768. Keep the 4 MiB ledger inside the 248 MiB native budget. Cap acquisition at 176 MiB and keep 40 MiB for cleanup. The 8 MiB limit applies only to full Pod lists, `running.json` and `loaded.json`. Limit each Pod metrics response to 512 KiB. After the first cleanup poll retry every 60 seconds on the six arms with the worker wait, every second on crun/WAMR and every half second on runc/Python. A reserve stop keeps the measurement on hold even if cleanup succeeds.
For all 100- and 400-Pod memory replays, check the gap from the end of the idle phase to the start of the loaded phase. Each retry while waiting for every Pod to be Running requires one second at 100 Pods or three seconds at 400 Pods. The gap must exceed the total wait on the owner’s monotonic clock. Allow up to one second less on the independent RAW clock.

The project readers use these Python APIs offline under [`modules.benchmarks.wasm_memory`](../../modules/benchmarks/wasm_memory/) on a preserved portable result.

| Reader | What to verify |
| --- | --- |
| [`replay.memory(directory)`](../../modules/benchmarks/wasm_memory/replay.py) | Check complete ten-Pod stock results and stock runs on the seven arms other than crun/WAMR and runc/Python at 100 and their admitted subset at 400. Verify native commands in order, both bindings, both sampling phases and final process absence. Ten Pods use membership watches. At 100 and 400 Pods check the full Pod set before and after the loaded phase and the active Job count around each attempt. Leave time for the final successful cleanup poll. Require the recorded duration on both owner clocks with a one-second allowance. Earlier stock captures at all three densities retain the 110-second load, seven-second waits and 16-attempt cap. Check phase order and waits, including attempts with missing Pod metrics. Keep every raw receipt, including baseline Node metrics retries. `discrete_samples_verified` leaves continuous coverage and scientific qualification open. |
| `memory_clock.replay(directory, phase)` | For ten Pods use `baseline` and `loaded`. Check worker clock observer, boot, owner RAW brackets, encoded uncertainty, both Linux reads and provisional exclusions. The 150-second and earlier 110-second loads require RAW spans of at least 149 and 109 seconds respectively. |
| `memory_membership.replay(directory)` | For ten Pods verify idle creation fence, loaded Job and Pod watches from exact list versions, zero restarts, live tails followed by UID-matched deletions and separate cleanup. Reject expired history, missing tails and substitutions. |
| `dense_memory_replay.replay(directory)` | Check admitted dense cases, both runtime bindings, unchanged CRI lifetimes, sampled Job and Linux boundaries and cleanup. Use the project reader for the phase checks. |

### Development memory comparisons

Use one stock result per available arm and density. Record original run IDs, source revisions, settings and failures. Keep the [earlier selection](../rework_kickoff.md#r12-coverage) separate from measurements with rebuilt engines or different acquisition settings. The private Metrics Server investigation has stopped. Its data remain separate and its code and rebuild instructions are preserved at `026986ed`. If ordinary methods fail to answer the selected question, bring the concrete problem and simplest remedy to the maintainer. Resuming instrumentation requires explicit approval.

The [memory reader](../../projects/wasm-memory/memory_results.py) accepts one portable stock result with `read_case(directory)`. It applies the same experiment and guest checks as the [startup reader](#startup-evidence) and accepts either original or sorted YAML keys in a local memory experiment. Require acceptance and cleanup, replay without holds in both phases, no reserve stop and the original one-container Pods at both loaded boundaries.

At ten Pods check the membership watches. At 100 and 400 match individual Job and Pod UIDs and object versions across the window. In both native bindings check the initial application logs, attempt-zero CRI identities, active lifetimes and process generations on the same worker boot. With exclusive management by the recorded kubelet and containerd these checks support concurrent occupancy by the original applications. They cannot prove uninterrupted CPU scheduling or continuous measurement.

For stock use only jointly enclosed attempts under the provisional clock bounds. The [Metrics API](https://kubernetes.io/docs/reference/external-api/metrics.v1beta1/) reports a timestamp and window. Even when the full encoded interval fits, an aggregate response cannot establish when the producer fetched the value. Apply the [stock protocol](#memory-windows-and-replay) for conflicting timestamps. Only the seven arms other than crun/WAMR and runc/Python allow a stock result with quarantined attempts under load. Hold timestamp regressions. Count each eligible Linux acquisition. For each metrics source and phase count identical repeats of a timestamp once. Require at least two advancing distinct timestamps per source among joint attempts.

For Figures 3–7 and 10 use arithmetic means of bytes within each phase. Divide the following signed differences by the number of original bound containers and by 1,048,576 to report MiB per container.

- For Kubernetes subtract the idle mean of the worker’s [memory working set](https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/#memory) from its loaded mean. Use NodeMetrics for both.
- For Linux subtract the loaded mean of the worker’s `free --bytes` free column from its idle mean.

Both measures include background activity. Separately average the loaded PodMetrics memory values within each application container, then give each container equal weight. For Figure 10 weight each of the three densities equally. Show an incomplete series as missing and retain the available density values. Never fill gaps with zero.

To generate Figures 3–7 and 10, set the Bash array `runs` to the 26 selected memory result directories. Use a new `output` outside those directories.

```bash
PYTHONPATH=. python3 projects/wasm-memory/memory_figures.py --output-dir "$output" "${runs[@]}"
```

Keep the six PDFs with `analysis.json`. The file includes the run and input identities, requested durations and attempt caps, attempt selections, quantities and signed estimates. The reader rejects differing acquisition settings within a phase at the same density. Check the original run IDs separately. The selected stock series used 110 seconds of load at every density. The missing case and its incomplete Figure 10 mean are null. Retain the original results and source revisions with the selection.

The [archived collector](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/resource_manager/kubecontrol/cloud/resource_usage.py#L87-L110) read Node metrics and restricted Pod metrics to `kube-system`. Its [Linux counterpart](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/resource_manager/kubecontrol/cloud/resource_usage_os.py#L122-L156) kept used percentage and free memory. A [separate procedure](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/application/mem_usage/mem_usage.py#L119-L144) divided the change in free memory by replicas. The archived Wasm configurations selected `empty`, so the [separate execution path](https://github.com/atlarge-research/continuum/blob/2e1d6ed1022b660beb5b859fb8d21e327d8e97c7/application/application.py#L294-L295) cannot establish the formula behind the published figures. Historical normalization, timing and repetitions remain uncertain.

## Running and reporting Figures 3–10

Use the [profiles](#profiles-and-capacity) and the ordinary CLI. For startup select `projects/wasm-memory/r12-<arm>-pods<density>.yaml`. For memory use the corresponding [memory inputs](#memory-windows-and-replay). Give each invocation its own output directory. Keep only comparisons with matching hardware, software, pre-pull policy and measurement settings. The memory figures combine all three densities on one host. Use a single host per startup density and identify any host difference between figures.

- **Startup.** Bound the time from submission to the last of the [first Hello frames](#startup-evidence). Subtract the end of the create bracket from the latest lower bound and its start from the latest upper bound. This includes logging delay. Preserve nanoseconds and round displayed endpoints outwards.
- **Memory.** Verify that the requested runtime and all original applications run concurrently through load. Check the original Job, Pod and container identities, restarts and paired runtime observations. Use the [signed worker estimates](#development-memory-comparisons) and retain gaps and exclusions. These observations cannot establish exact internal scrape times.
- **Coverage.** Figures 8–9 use nine ten-Pod and eight 400-Pod startup results. The nine 100-Pod starts check functionality. Figures 3–7 and 10 use 26 memory results. Keep shim/Wasmer at 400 Pods and its incomplete mean visibly missing. Neither troubleshooting nor a modified configuration fills a gap.

Regenerate the figures from the selected runs. Report the source, hardware, software and workload differences, measurement method, units and limitations alongside the published comparison. A single observation describes that case. Document differing trends and investigate concrete errors. Reuse valid development results for the same claim. Reserve the complete new series for [formal acceptance](../development/rework_milestone_release_plan.md#5-exact-candidate-acceptance).

## Historical CSV analysis

[analysis.py](../../projects/wasm-memory/analysis.py) is a pure Python API. `load_catalog(mapping)` checks identity. `analyze_run(catalog, case_id, sources, evidence)` consumes caller-supplied bytes and proof references. `analyze_matrix(catalog, runs)` compares all 27 cases for one pass and repetition. Supply `name`, `role` (`legacy-kubernetes` or `legacy-free`), `raw`, `bytes` and `sha256` for each source. Preserve actual rows, timestamps and units. Supply invocation, source, arm, worker, boot, Job, placements, clocks, coverage and exact Pod/container bindings independently.

The Kubernetes collector stripped units and converted Gi with 1000. Interpret explicit Mi/Gi as binary only when present. Leave bare values and the historical Linux KB scale unresolved. Both collectors slept for elapsed work instead of the remaining interval. Preserve observed cadence. Reject malformed, nonmonotonic or out-of-window-only sources. Samples on either side cannot fill a gap. The limits are 32 buffers, 16 MiB total with evidence, 1 MiB per line, 100,000 rows and 16 MiB annotated output. Keep originals if annotations overflow.

`raw_consistent`, `evidence_consistent` and `matrix_consistent` describe internal checks only. Historical producer and authenticity holds survive them. Use the current result readers above for new measurements.
