# Continuum rework plan

## Current position

BR23 replaces the old framework on `main` with one modular execution path and a bounded set of working research and teaching workflows. The ordinary CLI runs real cases. Integration, scientific qualification and release acceptance remain open. No candidate is frozen. The extended offline audit passed 3,008 tests and all 11 checks at `4d5cc2ca`. Check the current diff, source and worktree before using it.

**Next task · SCOPE · check the historical replacements**

Trace the 18 cases with differing settings and the 14 absent port paths to the [selected cases](development/reproduction_inventory.md#br23-projects-and-case-manifest). Separate deliberate changes from missing coverage and verify the consumers before any retirement.

Keep functional startup and [R12](#r12-coverage) timing and memory claims separate. The [shim/Wasmer 400 case](../projects/wasm-memory/r12-shim-wasmer-pods400.yaml) remains on hold for a [release decision](development/reproduction_inventory.md#r12-webassembly-paper). Preserve the published matrix, deadlines and original start checks.

**Maintainer dependencies.** Escalate blocked scientific cases, missing capacity, changed claims and removals outside the exact approvals with evidence and options. Confirm account and allocation authority before teaching runs. Publication, the node4 maintenance pause and final merge each have a separate decision point in the [release policy](development/rework_milestone_release_plan.md). This plan conveys no live or external authority.

## Agreed merge scope

Keep the common contracts small enough for a new module to join through discovery. Ship only dependency-closed capabilities needed by the selected users, studies and lessons. Prove them through the ordinary CLI, including an independently sourced workload. Leave the tree usable from a clean checkout. Preserve historical sources and attribution without shipping obsolete execution paths. [Engineering principles](development/rework_plan_stack.md) · [Case and figure contracts](development/reproduction_inventory.md#br23-projects-and-case-manifest)

### Continuum 1.0 in one repository

- **Framework** — Core coordinates reusable infrastructure, software and benchmark modules. Discovery, planning and execution must work without importing project or development code.
- **Research and teaching** — Studies and lessons in `projects/` own their cases, protocols and analysis. They run the ordinary CLI and read saved results.
- **Development** — `tests/` and `scripts/test/` exercise the same interfaces. Automate repetitive work and safeguards against costly mistakes.

As features change, move tests with their behavior. Extract shared fixtures where tests call another test’s `setUp`. Retire obsolete paths and callers after replacement checks and approvals.

### Retained module manifest

| Layer | Required coverage |
| --- | --- |
| Infrastructure | QEMU/libvirt locally and on scheduled workers, SSH, pinning, registry staging, owner-local caches, heterogeneous same-tier guests, retained resume and owned deletion. Shared guest networking covers directed traffic control, netperf and Mahimahi. |
| Software | Kubernetes, KubeEdge, KubeControl, kube_kata, Docker/Mosquitto endpoint runtime, software-free runs, opt-in Prometheus/Grafana, Knative Serving and ingress, selected Wasm handlers and classroom MPI Operator. Use explicit paired endpoints for Mist. |
| Benchmarks | Bundled and external workloads, ordinary and Knative image classification, signal classification, translation, Columbo trace, Kata startup, capacity, memory and CPU stress, Wasm startup and memory. |
| Assets and projects | Target `applications/` for first-party workloads and builds. Keep studies, typed DSL and teaching cases and analysis under `projects/`. Move remaining legacy assets only with their consumers, provenance and build checks. |

## Implementation packets

Resume the active problem first. Work serially in the order below and revisit prerequisites as needed. **✓** marks the named development check only. **Partial** means incomplete coverage, **Hold** a failure or missing proof and **Pending** an unrun gate. Replace results in place and preserve failures [privately](#private-results).

### Scope and framework

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **SCOPE** (active) | Agreed scope | Partial · [Example checks](../tests/integration/test_example_configs.py) cover all 47 shipped YAMLs. With an empty home, 19/26 experiments plan directly and seven need operator fixtures. The [inventory](development/configuration_inventory.md) readback at `665cace` checked 257 earlier dispositions, 35 historical rows and 419 + 11 conditional paths. R01, R02 and R07 link 138 cases to 129 source CFGs. Selected topology, memory or Pod counts differ in 18 comparisons. Private `development/scope/inputs-665cace.fT96q8QO/snapshot.json` records sources and limits. | Verify each replacement including absent paths, differing settings and shared inputs. Recheck owners, consumers, exclusions, capacity, pins and runtime behavior. |
| **CFG** | SCOPE contract | ✓ [Typed composition](architecture/configuration_restructuring_design.md#71-br23-configuration-and-module-cutover) resolved three documents offline and through the CLI. | Recheck deterministic add/remove without core edits for all three kinds, read-only options, defaults, assignment, selectors and unknown, duplicate or missing dependencies. |
| **RUN** | CFG | ✓ [Planner and CLI](architecture/runtime_execution_pipeline.md) exercised same-tier pairs, cold/warm QEMU and retained locks. Five of seven account names selected the wrong QEMU base or recipe offline. After matching the [leading tier](../infrastructure/orchestration_schema.py), all seven matched and cache checks rejected three changed endpoint recipes (`development/host/tier-6237f1db.GgQTUUs2/`). Both [inventories and six overlay maps](../tests/unit/test_qemu_guest_identity.py) matched across two synthetic owners. | Recheck heterogeneous specs through placement, defaults through image choice and replay, phase rejection, incompatible resume, credential, cache and teardown isolation. |
| **IMAGE** | CFG descriptors | ✓ [Cold A3/B3 builds](architecture/runtime_execution_pipeline.md#br23-workload-image-release) matched role manifests for the pinned flower workload. Private builds only. | Close every selected build, acquisition and license check. Reject cache mismatches, qualify exact digests before freeze and obtain separate upload authority for `redplanet00` and public cold-pull proof. |
| **BENCH** | RUN, IMAGE | ✓ [Scoped procedures and portable bundles](architecture/runtime_execution_pipeline.md#br23-benchmark-procedure-and-results) exercised offline readback and native replay. | Verify moved-bundle readback, invalid input, missing data and cleanup outcomes independently. Complete both integrated workload proofs at CUT. |
| **LAYOUT** | CFG, RUN, BENCH | Partial · [Isolated Python](../tests/unit/test_resolved_experiment.py) discovered 19 modules, imported every runtime and planned two VMs without project or development imports. [KubeControl](../modules/software/kubecontrol/archive.py) checks archives independently. The [R03 CLI](../projects/columbo/analysis.py) returned 0 for complete synthetic input and 1 for a hold using the [benchmark reader](../modules/benchmarks/empty/analysis.py). Shared readers reject non-finite JSON and nonregular inputs. The [WAMR pilots](#r12-coverage) ran the CLI on node2 with `projects`, `scripts`, `tests` and `.codex` outside the source tree. [Offline CLI checks](../tests/unit/test_pilot_execution.py) ran the combined and three-leg producers with inert host effects. A teardown failure returned 1 and preserved the failed attempt. The [coordinator](../modules/pilot_execution.py) now derives admission from resolved inputs on every invocation. | Recheck clean imports and retained execution on the final layout at CUT. |

### Platform and shared workload paths

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **SOFT** | RUN | ✓ [Software plans and roles](architecture/software_module_architecture_plan.md) ran Kubernetes, KubeEdge, endpoints and four-guest monitoring pilots. | Check assignments, readiness, software-free path and exact retained monitoring case with controller capability, revisions, both services, owned forwards and SSH hints. |
| **HOST** | RUN, SOFT | Partial · [Python 3.12 and Ansible](guides/smoke_runner_isolation.md) exercised package, cgroup-v2 and Jammy Kubernetes/Knative paths. Two offline [guest builds](guides/smoke_runner_isolation.md#bundle-identity) from five pinned inputs under umasks 077 and 022 matched the approved archive and member manifest byte for byte (`development/host/python-b3820da.kU2ixWca/`). | Prove executables, interpreters, package tasks, workloads and COURSE images on 22.04. Repeat affected checks after the node4 upgrade. |
| **LINK** | RUN identities | ✓ [Directed links](development/reproduction_inventory.md#selected-figure-restoration) passed ordinary 4g and asymmetric endpoint-pair tests on `3e46b3f`. | Compare both directions of native policy and measured netperf with the effective plan on final paths. |
| **VISION** | BENCH, SOFT, LINK, IMAGE | ✓ [Classification](applications/image_classification.md) ran MQTT, local and paired pilots including ten Mist pairs. | Verify all placements, unequal pair specs, broker readiness, pins, link settings, latency provenance and exact outcomes. |
| **SIGNAL-FIXTURE** | Approved mirror | ✓ [PlantSounds](projects/edgeless-signal.md) tested a balanced 32-sample fixture, fitted model and reference predictions offline. | Recheck mirror checksum, plant separation, sample identities, preprocessing, model, terms and reproducibility. |
| **FAAS** | SOFT, BENCH, VISION, SIGNAL-FIXTURE | ✓ [Knative](development/reproduction_inventory.md#knative-serverless-qualification-for-br23) passed smallest-worker, eight-endpoint, signal and two-host retained pilots. | Verify ingress, endpoint, image closure, predictions, achieved rates, replica behavior and effective policy per case. Reserve the seven-VM gate for ACCEPT. |

### Research projects

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **COL-ART** | Recovered archive, IMAGE | ✓ [Instrumented Kubernetes](projects/columbo_on_continuum.md#br23-instrumented-kubernetes) rebuilt from pinned source, patch and compiler. Component checks passed. | Verify acquisition off the personal mount, bad-artifact rejection, archive and image identities, distinct stock and shared Kata pins. |
| **COL-RUN** | COL-ART, BENCH, SOFT | ✓ [R03 call_1](projects/columbo.md) replayed six bounded events on `ca46e11`. | Repeat clean-cache case with all six finite current-Pod times and bounds, annotated output, readiness and cleanup. |
| **KATA** | SOFT, COL-ART, BENCH | Partial · [R04](projects/kube_kata_on_continuum.md) exercised devmapper reboot. Both node2 QEMU/overlayfs pilots on `30568d7` completed 100 original Pods, captured 100 current trace anchors and passed cleanup, teardown and four-host rechecks. Each had eight complete acquisitions without skips. Median [resource clock](../tests/unit/test_kata_causal_inputs.py) spacing was 20.53–20.58 ms early and 100.95–101.07 ms later. See `supplement.json` in each `development/kata/` directory. `r04-clock-burst-20261217.CIxvFTlB` (`cache_worker: false`) bounded 47/48 values and ordered 99/100 stage chains. Read 2 lacked worker NodeMetrics. All four CSVs held. `r04-clock-guide-20261217.cQvvZPPp` (guide, `cache_worker: true`) ordered 100/100, reproduced 48/48 values and exported all four development CSVs. It bounded 44/48 including all 30 interior rows. Scrape order remained uncertain for all four Pod metrics rows at read 8. Qualification remains open. | Resolve clock and producer gaps. Verify runc, both hypervisors, nested KVM, guest-owned storage, retry, independent R04 traces, four CSV families and teardown. |
| **WASM-RT** | SOFT, BENCH, IMAGE | ✓ [All nine R12 arms](development/reproduction_inventory.md#r12-webassembly-paper) passed ten-Pod startup on the runc/overlayfs cohort. | Verify each engine, shim and Python control independently with pinned native identities. Check worker memory, slots, CNI and cache isolation at density. |
| **WASM-STUDY** | WASM-RT, BENCH | Partial · [R12](#r12-coverage) has 26/27 functional startup passes, worker clock bounds for crun/WAMR at 10 and 400 Pods and discrete samples for 26/27 memory cases. All six new [stock cases](projects/wasm-memory.md#memory-windows-and-replay) passed at 400 Pods on node2, including one repeat. Seven shim/Wasmer startup attempts at 400 held. [Exact producer checks](../tests/unit/test_wasm_producer_replay.py) reject timestamp regressions, conflicting repeats, mixed ledger records and forward references. Five private reports replayed unchanged, including one hold. | Qualify concurrency and both memory sources, resolve the blocked density and regenerate Figures 3–10. |
| **STRESS** | KATA, BENCH, IMAGE | ✓ [Timed Jobs](development/reproduction_inventory.md#cpu-stress-benchmark) measured eight runc Pods after separate warmup. | Extend to Kata. Verify explicit completions, runtime, placement, submission through completion, baseline and CPU coverage through last completion, scoped cleanup. |
| **KATA-STUDY** | KATA, STRESS, capacity | Hold · [R07](projects/kube_kata_on_continuum.md#br23-thesis-reproduction) catalogs 42 cases. CPU pilot ran. Both 1,000-Pod attempts failed. | Complete startup and CPU strong/weak scaling, matched devmapper and two-worker breakdowns, memory at 100, capacity attribution and cleanup, analysis, figures and tables. |
| **REPLAY** | LINK, HOST | ✓ [Guest replay](development/reproduction_inventory.md#cellular-trace-replay) exercised five presets and supplied traces on selected routes. | Close directional cloud and edge coverage, independent core delays, management bypass, failure cleanup, build and trace identities. |
| **TRANSLATE** | BENCH, SOFT, REPLAY, IMAGE | ✓ [R14](projects/cellular-network.md) ran functional standard and Verizon LTE comparisons. | Verify 53 ordered requests per arm, expected outputs, exact counts, timing and teardown. Original thesis equivalence remains unproved. |
| **FAST** | VISION, FAAS for Figure 7 | Partial · [R01](projects/fastcontinuum-2023.md) ran a Figure 4 cloud pilot and 17/55 Figure 6 cases. The 40 ms one-CPU preparation is offline. | Replace repetitive Figure 6–7 YAML with project-local templates only if all 67 inputs regenerate byte-for-byte, preserving IDs, pins and readers. Complete four placements, nine scaling, 55 latency/resource and twelve Knative cases. Resolve clock limitations and regenerate Figures 4–7. |
| **CCGRID** | VISION, reservations | Partial · [R02](projects/ccgrid-2023.md) ran Figure 6 Mist and edge-small pilots. Four Figure 8 inputs replayed with qualification held. | Reserve both 51-guest shapes. Run four deployments three times each, nine scaling cases and normalized heatmap. Share only identical protocols. Regenerate Figures 6–8. |
| **DSL** | CFG, VISION | ✓ [R05 TypeScript emitter](projects/typed-dsl.md) produced a working CLI example on `647c3f7`. | Repeat independent plan comparison, type and semantic rejection checks and the emitted run. |
| **SIGNAL-RUN** | SIGNAL-FIXTURE, BENCH, FAAS | ✓ [R06 HTTP inference](projects/edgeless-signal.md) matched 32/32 predictions and 24/32 labels on `29e14ae`. | Verify ordered identities, offline agreement, separate label accuracy, rates, timings and teardown. |
| **COURSE** | HOST pilot, SOFT | Partial · [Prepared import](architecture/qemu_cache_contract.md) exercised earlier paired accounts. Updated Focal donor sealed, profiles checked offline. | Verify approved same-host accounts with current seed, login, owner cache hits, overlays, fresh keys, both SSH hops and first allocation stability. |
| **MPI** | COURSE, LINK, IMAGE | ✓ [MPI Operator lesson](projects/mpi-classroom.md) ran distributed and shaped cases on `063e4e4`. | Verify student single-VM, distributed and delay/jitter runs, rank placement, results, times, rule and Job cleanup and continued peer access. |

### R12 coverage

| Startup arm | 10 | 100 | 400 | Peak Pods in Running phase at 400 | Peak running application containers at 400 |
| --- | --- | --- | --- | ---: | ---: |
| crun/WAMR | Pass | Pass | Pass | 354 | 352 |
| crun/Wasmtime | Pass | Pass | Pass | 386 | 373 |
| crun/Wasmer | Pass | Pass | Pass | 335 | 333 |
| crun/WasmEdge | Pass | Pass | Pass | 394 | 392 |
| shim/Wasmtime | Pass | Pass | Pass | 348 | 343 |
| shim/Wasmer | Pass | Pass | Hold | — | — |
| shim/WasmEdge | Pass | Pass | Pass | 391 | 389 |
| crun/Python | Pass | Pass | Pass | 331 | 329 |
| runc/Python | Pass | Pass | Pass | 363 | 361 |

The table covers the original runs. Both peaks come from the same API lists and may occur at different times. Across 155 lists from eight completed runs, 30 Pods each appeared once in the Running phase with a successful exit already recorded for the bound application. See `r12-crun-python-400-20261216.aITLAWfe/sampling.YwcWP9Hh/peak_receipts_8.jsonl` in the private evidence root below.

[Offline replay](../modules/benchmarks/wasm_memory/replay.py) verified 1,628 commands across seven unchanged 100-Pod runs and held the eight original 400-Pod bundles lacking worker clock evidence. In those eight runs, 98 CRI Goodbye timestamps preceded the last Hello on the same worker. None did at 100 Pods. See `r12-cri-startup-frames-20261217.dyDuzMWf/worker-frames.jsonl`. Log timestamp order alone cannot establish occupancy.

On node2 at `1a21850`, two standalone crun/WAMR runs bounded the interval from Job submission to the last original Hello at 1.693–2.180 s for 10 Pods and 75.379–75.866 s for 400. One of 20 API lists at 400 showed all 400 Pods and their bound applications running. Both replays verified every original start, zero-exit completion and process absence. See `readback/readback-terminal.json` in `r12-crun-wamr-clock010-20261217.N0XSKVvp` and `r12-crun-wamr-clock400-20261217.CudDlPa6` and the latter’s `analysis.RIARDFt2/clock_inputs.json`. Continuous occupancy and comparable startup times remain unproved.

Earlier memory runs covered crun/WAMR and runc/Python at all three densities plus crun/Wasmtime and crun/WasmEdge at ten. Thirty application and sandbox pairs matched before and after sampling in three older captures. Those captures lack CRI lifetime fields and final container inventories. On node2 at `1a21850`, ten-Pod crun/Wasmer and crun/Python replays verified 468 and 502 commands respectively out of 512. Each verified ten starts, zero natural completions, 30 process absences and discrete baseline and loaded samples within provisional bounds. See `readback/readback-terminal.json` in `r12-crun-wasmer-memory010-20261217.azy68UuJ` and `r12-crun-python-memory010-20261217.zmZZ5IXM`. All four pilots on this revision passed workload cleanup, VM teardown and four-host rechecks. Require separate qualified measurements and fresh plots.

On node2 at `3534fb2`, ten-Pod shim/Wasmtime replay verified 368 commands, ten original starts, zero natural completions, 20 process absences, both discrete sample windows and cleanup. See `r12-shim-wasmtime-memory010-20261217.KDHgSSzm/readback/readback-terminal.json`.

On the same revision, ten-Pod shim/Wasmer stopped before submission. Both nodes were Ready and both Flannel Pods reported Running. Only the controller reported `FlannelIsUp`. The worker lacked `/run/flannel/subnet.env`. Offline replay reached subnet validation for all 25 retained final node lists from earlier passes. Repeating the failed list exhausted the [bounded wait](../tests/unit/test_kube_kata_runtime.py). In 18 runs both nodes were Ready before both reported Flannel up. The [capacity check](../modules/software/kubernetes/runtime.py) now makes at most five node queries with five-second waits and still verifies the assigned subnets on both guests. See `r12-shim-wasmer-memory010-20261217.H05RQQo2/readback/held-terminal.json`. Both pilots passed VM teardown and four-host rechecks.

On node2 at `f26c022`, ten-Pod shim/Wasmer and shim/WasmEdge replay verified 348 and 337 commands respectively. Each verified ten starts, zero natural completions, 20 process absences, discrete baseline and loaded samples, workload cleanup and VM teardown. Both four-host rechecks cleared. In each run only the controller reported `FlannelIsUp` on the first readiness query. Both nodes reported it by the first Pod capacity check. The native subnet reads are not retained. See `readback/readback-terminal.json` in `r12-shim-wasmer-memory010-20261217.pr26pXaN` and `r12-shim-wasmedge-memory010-20261217.iwKg54Qq`.

Each listed stock memory run on node2 verified all original starts, zero natural completions, workload cleanup, VM teardown and four-host rechecks. Replay checked three process absences per crun Pod and two per shim Pod. Idle and loaded count attempts meeting the joint provisional bounds out of 13 per phase. Repeated readings may share a timestamp. Native bytes exclude the ledger at 100 Pods and include it at 400. See `readback/readback-terminal.json` in each private run.

| Pods | Arm | Revision | Commands | Idle | Loaded | Native bytes | Ledger bytes | Private run |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 100 | crun/Wasmtime | `c7360e8` | 267 | 9 | 5 | 56,483,655 | 619,202 | `r12-crun-wasmtime-memory100-20261217.Kti6zYj4` |
| 100 | crun/Wasmer | `b2889e3` | 262 | 8 | 5 | 56,180,712 | 617,649 | `r12-crun-wasmer-memory100-20261217.4ozeI7Ny` |
| 100 | crun/WasmEdge | `a5df25c` | 253 | 8 | 5 | 55,161,001 | 761,431 | `r12-crun-wasmedge-memory100-20261217.FaftY5Uu` |
| 100 | crun/Python | `a5df25c` | 281 | 6 | 5 | 48,165,159 | 801,972 | `r12-crun-python-memory100-20261217.fWG5pyX5` |
| 100 | shim/Wasmtime | `a5df25c` | 262 | 8 | 7 | 47,506,088 | 608,107 | `r12-shim-wasmtime-memory100-20261217.xxrFEA3y` |
| 100 | shim/Wasmer | `bae7865` | 269 | 8 | 9 | 49,260,710 | 633,459 | `r12-shim-wasmer-memory100-20261217.BPVqGUUE` |
| 100 | shim/WasmEdge | `bae7865` | 262 | 8 | 9 | 47,498,897 | 731,791 | `r12-shim-wasmedge-memory100-20261217.HrALMmvb` |
| 400 | crun/Wasmtime | `f541ea9` | 465 | 7 | 5 | 192,100,602 | 2,289,453 | `r12-crun-wasmtime-memory400-20261217.MPtm6KS1` |
| 400 | crun/Wasmer | `f541ea9` | 466 | 9 | 4 | 193,104,070 | 2,287,238 | `r12-crun-wasmer-memory400-20261217.yY1aqd6S` |
| 400 | crun/WasmEdge | `f541ea9` | 459 | 8 | 5 | 191,823,129 | 2,845,058 | `r12-crun-wasmedge-memory400-20261217.6btgf7qv` |
| 400 | crun/Python | `f541ea9` | 564 | 9 | 4 | 161,466,413 | 3,000,373 | `r12-crun-python-memory400-20261217.ad44ujrl` |
| 400 | shim/Wasmtime | `f541ea9` | 461 | 7 | 10 | 160,153,709 | 2,249,523 | `r12-shim-wasmtime-memory400-20261217.WskRQVN6` |
| 400 | shim/WasmEdge | `f541ea9` | 458 | 8 | 7 | 160,394,638 | 2,724,748 | `r12-shim-wasmedge-memory400-20261217.6lrgb7MU` |

All six 400-Pod passes verified 50 native batches before the loaded window and 50 matching batches afterward. Each worker had 500 slots and a /22 Pod subnet. The samples establish neither continuous coverage nor comparable startup times.

The first shim/Wasmtime memory attempt at 400 Pods on `f541ea9` reported 400 Running Pods. One container had restarted after a shim task creation error (`StartError` 128, context canceled). Replay reproduced the rejection before any binding and the failed workload cleanup across 163 commands. UID-guarded deletion cleared the owned API and CRI entries. Process absence remains unverified. VM teardown and four-host rechecks passed. See `r12-shim-wasmtime-memory400-20261217.ERGq2YUB/readback/held-terminal.json`. The table includes the unchanged repeat. The cause remains open.

At 100 Pods the worker appeared on the eighth Metrics API query before the crun/Wasmer baseline. None of the measured phases needed a Node metrics retry. All seven 100-Pod receipts and the five ten-Pod passes above from `1a21850` through `f26c022` replayed unchanged.

The first 100-Pod shim/Wasmer memory attempt at `a5df25c` stopped on an empty worker log despite 100 Running Pods and zero restarts. Replay reproduced the failure across 112 commands. The final API and CRI lists were clear after UID-guarded deletion. No binding batch completed, so process cleanup remains unverified. VM teardown and four-host rechecks passed. See `r12-shim-wasmer-memory100-20261217.9FZ40bFI/readback/held-terminal.json`. With the [bounded first read](../tests/unit/test_wasm_startup_native.py) at `bae7865`, all 100 original logs matched on recheck. The earlier failure’s cause remains open.

The [WAMR case](../projects/wasm-memory/r12-crun-wamr-pods400.yaml) ran on node2 at `98be893` as `b10660fa-b4b8-4388-a5e4-e2073b190d1d`. Replay verified 400 original starts and zero-exit completions, absence of 1,200 process generations, workload cleanup and VM teardown. The 263-command replay used `~/continuum-evidence/development/wasm-memory/r12-wamr-startup400-20261216.iM9LFKzI/native-evidence.tar`, SHA-256 `4804dd1c79a468eeaea105c0d33bce0fdfacc37ec7a445374ac665a8f8976a1b`. The four-host recheck cleared after stale neighbor entries expired. The [earlier failure](development/rework_release_handoff.md#wamr400-startup-hold) remains unexplained. The largest worker wall-clock difference between an application’s Hello frame and its executable observation was 57.1 s across the earlier 221 bindings and 42.9 s across the repeat’s 400.

The two WasmEdge startup cases ran on node2 at `a033d71`. [crun](../projects/wasm-memory/r12-crun-wasmedge-pods100.yaml) and [shim](../projects/wasm-memory/r12-shim-wasmedge-pods100.yaml) both peaked at 100 sampled Running. Replay verified 100 original starts and zero-exit completions per arm, 300 distinct process absences for crun and 200 for shim, where each sandbox shares its host shim process. Workload cleanup and VM teardown passed on both routes. Four-host rechecks cleared after stale neighbor entries expired. The [earlier holds](development/rework_release_handoff.md#what-changed-for-the-other-engines) remain unexplained.

The receipts under `~/continuum-evidence/development/wasm-memory/` bind the run IDs to the archive and result hashes. Use `r12-crun-wasmedge-100-20261216.jYSL5Bp7/readback/readback-terminal.json` for crun and `r12-shim-wasmedge-100-20261216.B3FBFTet/readback/readback-terminal.json` for shim.

At 400 Pods on node2, [crun/Wasmer](../projects/wasm-memory/r12-crun-wasmer-pods400.yaml) and [crun/WasmEdge](../projects/wasm-memory/r12-crun-wasmedge-pods400.yaml) ran on `c2a7add`. Replay verified 338 and 248 commands respectively. Each verified 400 original starts, 400 zero-exit completions in 50 terminal batches and absence of 1,200 process generations. Workload cleanup, VM teardown and four-host rechecks passed. The receipts are `r12-crun-wasmer-400-20261216.LWiIfwvJ/readback/readback-terminal.json` and `r12-crun-wasmedge-400-20261216.fXCSVTWL/readback/readback-terminal.json` under the same evidence root.

On node2 at `ede7982`, replay verified 400 original starts and zero-exit completions each for [shim/Wasmtime and shim/WasmEdge](projects/wasm-memory.md#startup-evidence). Both verified 800 distinct process absences. Workload cleanup, VM teardown and four-host rechecks passed. See `readback/readback-terminal.json` under `r12-shim-wasmtime-400-20261216.10FR1oXi` and `r12-shim-wasmedge-400-20261216.F9YMGCtH` respectively.

Seven [shim/Wasmer](../projects/wasm-memory/r12-shim-wasmer-pods400.yaml) runs on node2 failed before binding all 400 original Pods. All seven verified absence of the captured process generations. Workload cleanup failed for the remaining Pods. VM teardown and four-host rechecks passed. See `readback/held-terminal.json` in each private run directory.

| Revision | Starts | Process absences | First incomplete batch | Private run |
| --- | ---: | ---: | --- | --- |
| `ede7982` | 56 | 112 | 24 Pods, SSH timeout. Only the request and empty streams survived. The ledger lacked arguments and status. | `r12-shim-wasmer-400-20261216.1EexCadU` |
| `6516bbc` | 1 | 2 | 21 Pods, 150 successful native replies but seven empty application logs at first read. Replay of 269 commands reproduced the rejection. | `r12-shim-wasmer-400-20261216.MEBrGNVc` |
| `dc26eb1` | 81 | 162 | 21 Pods, command 63 timed out after 35 s with empty streams. | `r12-shim-wasmer-400-20261216.1nMb8cS2` |
| `dc26eb1` | 63 | 126 | 3 Pods, command 53 timed out after 20 s with empty streams. Replay verified the preceding 24 bindings from the same API list. | `r12-shim-wasmer-400-20261216.GFWwOsS5` |
| `23b4f8d` | 136 | 272 | 24 Pods, command 81 timed out after 35 s on the foreground connection. | `r12-shim-wasmer-400-20261216.oEH0XMfn` |
| `23b4f8d` | 239 | 478 | 4 Pods, command 93 timed out after 20 s on the foreground connection. Replay verified the preceding 72 bindings from the same API list. | `r12-shim-wasmer-400-20261216.DT8YyqlD` |
| `7dec362` | 20 | 40 | 18 Pods, command 49 returned zero with 129 replies. Log eight was empty. The other 17 had both frames. | `r12-shim-wasmer-400-20261217.jwqatOsF` |

In `GFWwOsS5`, `observer/pressure.jsonl` has 64 worker samples. Runnable tasks peaked at 2,944. Across the 19 intervals when the latest command file stayed `command-0053.stdin`, CPU pressure was 87% (`some`) and CPU idle time averaged 2.9%. The [Wasmer 4.1.2 task manager](https://github.com/wasmerio/wasmer/blob/v4.1.2/lib/wasix/src/runtime/task_manager/tokio.rs#L53-L71) requests 800 pool threads if it sees all eight vCPUs. The samples establish neither the active code path nor the timeout cause.

Neither foreground timeout retained a remote exit or any output. In `DT8YyqlD` the last API list had 243 Running Pods and 242 running applications. The first bound application had already exited with code zero. The separate `observer/pressure.jsonl` and `observer/inspection.txt` cover 167 samples. Runnable tasks peaked at 30,464. Matching worker boot, host PID and start ticks linked 152 observations to 106 bound applications. Each scan retained up to eight processes with the highest thread counts above 128. Of those applications, 105 reached at least 800 threads in a sample. Another 81 observations had no verified match. In the last 16 samples the Python child was in state `D` and gained one CPU tick over 16.17 seconds. The blocked call remains unknown.

In `jwqatOsF`, worker wall stamps for logs seven and eight differed by 26.53 s. The worker returned without a traceback. Replay rejected the third batch after saving both empty files and left 380 Pods unverified. Neither a later start nor the cause of the earlier timeouts is established. `observer/analysis-inputs.json` pins the inputs for the private sample and batch comparisons. Replay the three foreground runs at their recorded revisions.

[crun/Python](../projects/wasm-memory/r12-crun-python-pods400.yaml) verified 361 bindings on `ede7982`. The next 24 applications logged their starts. In the subsequent containerd list, four had stopped with unchanged PIDs and one was absent. All 24 sandbox tasks were running. Replay reproduced the batch rejection and verified 1,083 process absences. Workload cleanup failed for 39 unverified Pods. VM teardown and the four-host recheck passed. See `r12-crun-python-400-20261216.wErBJar6/readback/held-terminal.json`.

The crun/Python repeat on node2 at `7679744` used grouped route checks. Replay verified 370 commands, 400 original starts and zero-exit completions and absence of 1,200 process generations. Workload cleanup, VM teardown and the four-host recheck passed. See `r12-crun-python-400-20261216.aITLAWfe/readback/readback-terminal.json`.

### Integration and release

After representative pilots, finish SCOPE and LAYOUT, then TESTS through CUT before the [node4 maintenance checkpoint](development/rework_milestone_release_plan.md#3-core-versus-modules).

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **TESTS** | Stable feature paths | Partial · Shared [Wasm](../tests/unit/wasm_memory_fixtures.py), [workload](../tests/unit/workload_fixtures.py), [pilot](../tests/unit/pilot_fixtures.py), [node](../tests/unit/node_artifact_fixtures.py), [software](../tests/unit/scoped_software_fixtures.py) and [clock fixtures](../tests/unit/empty_clock_fixtures.py) preserved the checked test identities and artifact bytes. Splitting the [runtime suite](../tests/unit/test_continuum_runtime.py) preserved 290 tests and added two [gateway checks](../tests/unit/test_qemu_generator.py). Separate runs passed 2,651 top-level, 160 [project](../tests/unit/project_cases/) and 191 [integration](guides/operational_testing_strategy.md#offline-development) tests, including 37 Ansible checks and GNU patch, before the QEMU additions. At `4d5cc2ca`, 962 mapped tests exercised 99/105 listed functions in the named suites. Four others ran in different suites. The runner invokes one in a subprocess and compatibility tests mock the last. Corrected the references. New [resolver tests](../tests/unit/test_resolved_experiment.py) reject both inline sections and wrong kinds or versions across all three documents. | Preserve negative tests and combined discovery. Retire the [coverage manifest](../scripts/test/coverage_manifest.json) and [claims checker](../scripts/test/check_release_claims.py) after equivalent coverage review and path approval. Update audit, tests, skills and guidance together. Reassess dependencies, lint scope and proportional review with the maintainer. |
| **RUNNER** | Native receipts | Partial · [Launch and replay](../scripts/test/check_results.py) reject failed and unreachable hosts on either stream despite a zero exit and valid receipt. Six local Ansible scenarios passed 48 runner and 18 native checks. [Shared selections](../scripts/test/support/scenarios.py) matched 41 wrapper comparisons, including 38 inert launches. Cancellation preserved cleanup errors. [Indexed results](../scripts/test/support/result_files.py) store each stream once. Inspection matched 1,053 legacy files and refused 153 unavailable files. Offline [candidate checks](../tests/unit/test_check_results.py) required the same extended audit digest on all twelve executions. Routine audits preserved eligibility. Changed reports and interrupted extended attempts blocked acceptance. | Verify [both physical passes](guides/smoke_runner_isolation.md#candidate-evidence) on one clean candidate. Keep failed-run inspection and pruning safeguards intact. |
| **MANUAL** | Stable CLI, HOST pilot, SCOPE | Partial · [First experiment](guides/developer_walkthrough.md) planned two VMs and a private one-VM case offline. Live walkthrough pending. | Ship the essential [1.0 manual](README.md) before freeze. From a clean checkout using only that manual, verify installation, prerequisites, examples, configuration, first run, results, resume, cleanup and diagnosis. Show module extension, project reproduction and supported limits. |
| **CUT** | SCOPE, LAYOUT, TESTS, RUNNER, MANUAL and retained paths | Partial · Archived CFG rejection checked. Legacy consumers remain. | Resolve 119 port and seven archive conditions, including replication scripts. Retire the [old network reader](../scripts/test/verify_network_profiles.py) once historical consumers close. Verify clean imports, single CLI, Ansible, builds, retired input rejection, project index, bundled and external digest-pinned proofs, placement, portable results, diagnosed failure and zero unaccounted paths. |
| **ACCEPT** | CUT, pins, reviewed protocols, confirmed maintenance and upgraded-host proof | Pending · [Acceptance](development/rework_milestone_release_plan.md#5-exact-candidate-acceptance) has no frozen passes. | Freeze a clean SHA. Audit and lint, run two consecutive full physical `operational_regression` passes, then remaining live gates and studies with retained Knative last. Verify the manual during matching gates. Inspect raw results and actual cleanup or retention. Keep evidence private while frozen. |
| **RELEASE** | ACCEPT | Pending · [Historical coverage](development/configuration_inventory.md#historical-coverage) preserved. No candidate review. | Independently review the full branch diff including whitespace, sources, inventories, backlog, figures, pins, authorized publication and cold pulls, Git storage, receipts and limitations. Request explicit maintainer decision. |

### Starting a task

Prove the smallest representative case through normal tools. Check the real target once, build or resolve pinned inputs, run the ordinary CLI, inspect outputs and ownership, and diagnose the first failed boundary. Add an observer only for a specific missing fact. Preserve product admission, trust and state checks.

### What the evidence supports

Compare historical sources when resolving [migration decisions](development/configuration_inventory.md) and during required source reviews. Retire each migration check when its purpose is fulfilled. Keep source pins, attribution and regression tests for current behavior.

Development passes are bounded to their sources. Scientific qualification additionally requires a declared protocol, comparable measurements, complete coverage, uncertainty and reproducible analysis. Before CUT, supply runnable cases, pilot evidence, fixture-tested readers rejecting failed or missing inputs and full-run protocols. At ACCEPT regenerate selected outputs from exact candidate run IDs and explain deviations. Any change to the candidate, including documentation, restarts exact-source gates.

## After merge or preserved for later selection

- **After merge, simplify documentation separately.** Retire spent migration plans, inventories and acceptance instructions once evidence obligations are discharged. Keep the 1.0 manual, useful development guidance, source pins, notices, lessons and factual receipts. Finish public presentation and deeper reference material as needed.
- Restore bare metal, GCP and AWS individually through scoped PRs with configuration, tests, guidance and proof. GCP enables remaining FAST Figure 4 comparisons. Requalify guest routing for each provider. Preserve the smaller GCP artifact and ARM for later selection.
- Qualify 24.04 hosts, mixed 22.04/24.04 operation and separately rebuilt 24.04 guest and course images. Wider studies, extra profiles and timing beyond approved measurements need new scope.
- Port the live closed-loop digital twin, Scaphandre/EScheduler thesis and local/cloud/edge offloading lesson separately. Discuss OpenCraft. Preserve [unassigned work](development/reproduction_inventory.md#deferred-and-historical-dispositions) and [branch sources](development/rework_plan_stack.md#br23-branch-dispositions).
- Revisit [issue 24](https://github.com/atlarge-research/continuum/issues/24) where KubeEdge duplicates prerequisites. Prioritize [optional interfaces](development/rework_plan_stack.md#optional-post-merge-ideas) only from demonstrated needs. Database, generalized recovery, scheduler redesign and package hub proposals stay retired.

## Private results

Update the matching row in place with the check, result and limit. Keep raw inputs, source revision, commands, outputs and failures outside Git. For new runs use a private sibling such as `~/continuum-evidence/development/<area>/<run-id>/`, `acceptance/<revision>/<run-id>/` or `research/<project>/<case>/<run-id>/`. Preserve canonical paths for readback. Keep existing node4 archives and runtime data under `/mnt/sdc/continuum_migration_evidence/` and `/mnt/sdc/continuum_smoke/` at their recorded paths. Follow the [retention review](guides/smoke_runner_isolation.md#artifact-retention-review) before any cleanup. The [engineering lessons](development/rework_release_handoff.md) identify durable sources.
