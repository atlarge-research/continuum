# Continuum rework plan

## Current position

BR23 replaces the old framework on `main` with one modular execution path and a bounded set of working research and teaching workflows. The ordinary CLI runs real cases. Integration, scientific qualification and release acceptance remain open. No candidate is frozen. At `aac245fa`, the extended offline audit passed all eight required checks including 3,403 tests. Both lint checks passed. Check the current diff, source and worktree before using it.

**Next task · KATA-STUDY · R07 startup and placement**

Distinguish earlier kubelet syncs from the sync that started each application in the [breakdowns](projects/kata-isolation.md#two-worker-startup-breakdowns). Check the original [R04 journals](#research-projects) and all four two-worker runs. Then make the CPU placement checks reproducible on moved results and resume [R12](#r12-coverage). Keep the [capacity attempts](#r07-capacity-pilots) on hold pending the maintainer’s decision.

Keep functional startup and [R12](#r12-coverage) timing and memory claims separate. Under the [maintainer decision](development/reproduction_inventory.md#r12-webassembly-paper), shim/Wasmer at 400 Pods remains in the matrix as one unqualified 1.0 limitation on the tested setup. It can remain open at merge. Qualify the other 26 cases.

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
| **SCOPE** (active) | Agreed scope | Partial · [Example checks](../tests/integration/test_example_configs.py) cover all 47 shipped YAMLs. With an empty home, 19/26 experiments plan directly and seven need operator fixtures. The [inventory](development/configuration_inventory.md) readback at `665cace` checked 257 earlier dispositions, 35 historical rows and 419 + 11 conditional paths. At `60654437`, all 133 conditional ports mapped to 147 target labels, including 14 absent paths. The 18 differences at that revision reflect R01 sender counts, paired Mist, Knative worker memory and R07’s 100 instead of 50 Pods. Keep nine shared inputs and six identical Kata source pairs distinct. Paper and model scripts still reference 72 and four tracked CFGs respectively. Private `development/scope/inputs-665cace.fT96q8QO/snapshot.json` and `development/scope/ports-60654437.7NlAuJxZ/ports.json` record those checks. All 18 [R07 CPU sources](projects/kata-isolation.md#cpu-comparison) matched their archive pins. Seventeen request two vCPUs per VM. Two-worker strong Kata-QEMU requests four. The matched design uses two pinned cores, full quota and 16 GiB on each VM. Five sizing and archive mutations failed (`development/scope/r07-cpu-8ebc3f7a.RbZrGLN8/sizing.json`). The [generator](../projects/kata-isolation/cpu.py) preserved all 18 comparison inputs and produced the separate [four-vCPU pilot](#r07-cpu-pilots). The [R07 catalog](../projects/kata-isolation/cases.json) matched all 41 historical CFGs, with 35 distinct contents. Their 35 matched pilots and one separate four-core pilot reproduced the selected settings, including the [memory count](projects/kata-isolation.md#memory-comparison) and [CPU exception](projects/kata-isolation.md#cpu-comparison). Six equivalent pairs shared pilots. Literal paths occur in two guides, the catalog and the startup reader. The one-worker QEMU/overlayfs source also serves R04 and M2. See `development/scope/r07-ports-aac245fa.rmXdzBuB/`. | Verify remaining ports and consumers before removal, including consumers of the four-core source. Recheck owners, exclusions, capacity, pins and runtime behavior. |
| **CFG** | SCOPE contract | ✓ [Typed composition](architecture/configuration_restructuring_design.md#71-br23-configuration-and-module-cutover) resolved three documents offline and through the CLI. | Recheck deterministic add/remove without core edits for all three kinds, read-only options, defaults, assignment, selectors and unknown, duplicate or missing dependencies. |
| **RUN** | CFG | Partial · [Planner and CLI](architecture/runtime_execution_pipeline.md) exercised same-tier pairs, cold/warm QEMU and retained locks. After matching the [leading tier](../infrastructure/orchestration_schema.py), all seven account-name cases passed and three changed endpoint recipes failed cache validation (`development/host/tier-6237f1db.GgQTUUs2/`). [Seed policy 2](architecture/qemu_cache_contract.md#baked-inputs) removes the static Netplan file before shutdown. Focal and Jammy fixtures rejected missing and policy-1 markers even at the original checkout path. A failed seal withheld readiness. At `27c0f6eb` the stopped Jammy base and its copy had empty Netplan directories. After a backing path change, `qemu-img compare` confirmed guest-visible equality. The first copy lost read access on libvirt ownership transfer. A fresh copy retaining operator read access preserved all five cache hashes and inodes across reuse. At `8ebc3f7a` both stopped Focal bases had policy-2 markers and empty Netplan directories in verified disk copies. Warm Focal reuse remains open. | Recheck heterogeneous specs through placement, defaults through image choice and replay, phase rejection, incompatible resume, credential, cache and teardown isolation. |
| **IMAGE** | CFG descriptors | ✓ [Cold A3/B3 builds](architecture/runtime_execution_pipeline.md#br23-workload-image-release) matched role manifests for the pinned flower workload. Private builds only. | Close every selected build, acquisition and license check. Reject cache mismatches, qualify exact digests before freeze and obtain separate upload authority for `redplanet00` and public cold-pull proof. |
| **BENCH** | RUN, IMAGE | ✓ [Scoped procedures and portable bundles](architecture/runtime_execution_pipeline.md#br23-benchmark-procedure-and-results) exercised offline readback and native replay. | Verify moved-bundle readback, invalid input, missing data and cleanup outcomes independently. Complete both integrated workload proofs at CUT. |
| **LAYOUT** | CFG, RUN, BENCH | Partial · [Isolated Python](../tests/unit/test_resolved_experiment.py) discovered 19 modules, imported every runtime and planned two VMs without project or development imports. [KubeControl](../modules/software/kubecontrol/archive.py) checks archives independently. The [R03 CLI](../projects/columbo/analysis.py) returned 0 for complete synthetic input and 1 for a hold using the [benchmark reader](../modules/benchmarks/empty/analysis.py). Shared readers reject non-finite JSON and nonregular inputs. The [WAMR pilots](#r12-coverage) ran the CLI on node2 with `projects`, `scripts`, `tests` and `.codex` outside the source tree. [Offline CLI checks](../tests/unit/test_pilot_execution.py) ran the combined and three-leg producers with inert host effects. A teardown failure returned 1 and preserved the failed attempt. The [coordinator](../modules/pilot_execution.py) now derives admission from resolved inputs on every invocation. | Recheck clean imports and retained execution on the final layout at CUT. |

### Platform and shared workload paths

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **SOFT** | RUN | ✓ [Software plans and roles](architecture/software_module_architecture_plan.md) ran Kubernetes, KubeEdge, endpoints and four-guest monitoring pilots. [Docker role tests](../tests/integration/test_role_execution.py) reproduced APT reporting the updater lock owner on stdout and the final error on stderr. A transient lock cleared on attempt two. Five attempts exhausted the split-stream retry limit. Other holders, paths, codes and mixed diagnostics failed on the first attempt. | Check assignments, readiness, software-free path and exact retained monitoring case with controller capability, revisions, both services, owned forwards and SSH hints. |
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
| **WASM-STUDY** | WASM-RT, BENCH | Partial · [R12](#r12-coverage) has 26/27 functional startup passes, worker clock bounds for crun/WAMR at 10 and 400 Pods and discrete samples for 26/27 memory cases. All six new [stock cases](projects/wasm-memory.md#memory-windows-and-replay) passed at 400 Pods on node2, including one repeat. Nine shim/Wasmer starts at 400 held. At `5d1079bc` replay verified the SSH timeout and 128 process absences for 64 bound Pods. The other 336 remain unverified. [Exact producer checks](../tests/unit/test_wasm_producer_replay.py) reject timestamp regressions, conflicting repeats, mixed ledger records and forward references. Five private reports replayed unchanged, including one hold. | Qualify startup, concurrency and both memory sources for the other 26 cases. Mark the missing shim/Wasmer measurements in the affected plots of Figures 3–10. Preserve the criteria and omit substitutes. |
| **STRESS** | KATA, BENCH, IMAGE | Partial · [Replay](../tests/unit/test_stress_replay.py) verified both Jobs, placement, runtime, CPU reads and cleanup for all [15 moved pilots](#r07-cpu-pilots). Their 8,131 ledger entries and 254 samples yielded 697 distinct Pod and 241 worker observations. There were 1,036 missing Pod entries and 262 apparent gaps. [KVM checks](../tests/unit/test_empty_runtime.py) matched 200 R04 and 170 R07 processes including warmups. The [stress tests](../tests/unit/test_stress_runtime.py) restrict four vCPUs to eight Kata-QEMU Pods on two workers. Replay checked each Node capacity and worker counter set. The separate four-core pilot replayed 548 commands and 18 samples. The matched reader rejected the pilot and a [relabeled fixture](../tests/unit/project_cases/test_kata_cpu_results.py). All 16 moved results retained their command counts, sample counts, observed durations, poll widths and missing Pod counts with the [shared input checks](../modules/benchmarks/kube_kata_inputs.py). | Keep coverage, timing uncertainty and observation costs visible. Verify the full study protocol before scientific use. |
| **KATA-STUDY** | KATA, STRESS, capacity | Partial · [R07](projects/kube_kata_on_continuum.md#br23-thesis-reproduction) covers 42 cases. [Seventeen startup runs](#r07-startup-pilots) supplied 20 labels. The four strong two-worker runs also supplied the [breakdowns](#two-worker-startup). [Three memory runs](#r07-memory-pilots) and [15 CPU runs](#r07-cpu-pilots) supplied three and 18 labels. All 20 startup and 18 CPU inputs passed lint and admission. All four [capacity attempts](#r07-capacity-pilots) remain held. The same 110 configured slots and three system Pods left at most 107 for the measured Job. Both recent attempts passed cleanup. | Clarify earlier syncs, verify portable placement and resolve the capacity disposition. Complete scientific qualification, including clock scope and comparability. |
| **REPLAY** | LINK, HOST | ✓ [Guest replay](development/reproduction_inventory.md#cellular-trace-replay) exercised five presets and supplied traces on selected routes. | Close directional cloud and edge coverage, independent core delays, management bypass, failure cleanup, build and trace identities. |
| **TRANSLATE** | BENCH, SOFT, REPLAY, IMAGE | ✓ [R14](projects/cellular-network.md) ran functional standard and Verizon LTE comparisons. | Verify 53 ordered requests per arm, expected outputs, exact counts, timing and teardown. Original thesis equivalence remains unproved. |
| **FAST** | VISION, FAAS for Figure 7 | Partial · [R01](projects/fastcontinuum-2023.md) ran a Figure 4 cloud pilot and 17/55 Figure 6 cases. The 40 ms one-CPU preparation is offline. The [project generator](../projects/fastcontinuum-2023/inputs.py) and FAST reader matched all 67 names and 82,984 YAML bytes from `de6759c7` before and after removing the 55 Figure 6 and twelve Figure 7 inputs. [Tests](../tests/unit/project_cases/test_fastcontinuum_inputs.py) pin the complete set and check overwrite refusal. All 17 stored Figure 6 selections replayed unchanged. The nine [scaling](projects/fastcontinuum-2023.md#figure-5-endpoint-scaling-inputs) locks replay under both study IDs. Rehashed identity and policy changes and wrong image references fail. Invalid interpreter counts withhold load while preserving valid timings. | Complete four placements, nine scaling, 55 latency/resource and twelve Knative cases. Resolve clock limitations and regenerate Figures 4–7. |
| **CCGRID** | VISION, reservations | Partial · [R02](projects/ccgrid-2023.md) ran Figure 6 Mist and edge-small pilots. Four Figure 8 inputs replayed with qualification held. | Reserve both 51-guest shapes. Run four deployments three times each, nine scaling cases and normalized heatmap. Share only identical protocols. Regenerate Figures 6–8. |
| **DSL** | CFG, VISION | ✓ [R05 TypeScript emitter](projects/typed-dsl.md) produced a working CLI example on `647c3f7`. | Repeat independent plan comparison, type and semantic rejection checks and the emitted run. |
| **SIGNAL-RUN** | SIGNAL-FIXTURE, BENCH, FAAS | ✓ [R06 HTTP inference](projects/edgeless-signal.md) matched 32/32 predictions and 24/32 labels on `29e14ae`. | Verify ordered identities, offline agreement, separate label accuracy, rates, timings and teardown. |
| **COURSE** | HOST pilot, SOFT | Hold · [Prepared import](architecture/qemu_cache_contract.md#prepared-classroom-seed) exercised earlier paired accounts. The new destination recipe rejects the previous Focal donor’s seed policy. | Rebuild a Focal donor, verify sealing and review the new pins. Confirm account and allocation authority, then verify both logins, owner cache hits, overlays, fresh keys, both SSH hops and first allocation stability. |
| **MPI** | COURSE, LINK, IMAGE | ✓ [MPI Operator lesson](projects/mpi-classroom.md) ran distributed and shaped cases on `063e4e4`. | Verify student single-VM, distributed and delay/jitter runs, rank placement, results, times, rule and Job cleanup and continued peer access. |

### R07 startup pilots

The [startup reader](projects/kata-isolation.md#startup-results) checked 6,763 native commands across 17 successful pilots with 50 distinct VM identities. The three four-worker pairs shared runs after the archive and effective input checks. The two QEMU/devmapper controls stay outside the scaling plots. [Figures 5.1, 5.6 and 7.1](projects/kube_kata_on_continuum.md#br23-thesis-reproduction) and their JSON matched byte for byte with reversed inputs (`development/kata/r07-startup-figures-aac245fa.fPdxH06u/`).

From one to four workers the observed duration for 100 Pods fell by 44.1% for runc, 62.3% for QEMU/overlayfs and 58.6% for Firecracker. At 25 Pods per worker durations rose by 81.0%, 34.1% and 40.3% respectively. The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=34) also found sublinear gains at a fixed Pod count. The strong series also changed VM size. Cache settings, CPU models, tracing, measurement overhead and software revisions limit comparisons across the study.

#### One-worker startup

The [one-worker cases](projects/kata-isolation.md#startup-comparison) ran on node2. The controller and worker each had eight pinned vCPUs and 64 GiB for 100 Pods or four pinned vCPUs and 16 GiB for 25 Pods. Physical core assignments matched within each size. The Nodes reported the same kubelet, containerd, kernel and OS versions across all seven pilots. Find each private directory under `development/kata/` by suffix.

Polls start at one after submission. Elapsed time ends at the first full Running list. Poll width reaches back to the start of the last incomplete list. All original Pods were also Ready on the final timed list. The first subsequent Job status sometimes lagged that list. The next Job read always showed the full count.

| Runtime and storage | Pods | Source | Commands | First Running count (poll) | Last incomplete count (poll) | All Running (poll) | Ready in first Job read | Elapsed (s) | Poll width (s) | Pilot |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| runc/overlayfs | 100 | `fc322e62` | 445 | 1 (11) | 93 (22) | 23 | 100 | 19.286 | 1.127 | `QcVbSs11` |
| Kata-QEMU/overlayfs | 100 | `e28c5a41` | 315 | 4 (14) | 99 (92) | 93 | 99 | 77.194 | 1.106 | `BE7tiOrm` |
| Firecracker/devmapper | 100 | `e28c5a41` | 321 | 3 (54) | 97 (92) | 93 | 97 | 77.858 | 1.116 | `ysr0icM9` |
| Kata-QEMU/devmapper | 100 | `3ffce7b5` | 334 | 4 (62) | 97 (98) | 99 | 100 | 82.586 | 1.114 | `lyk1HVgW` |
| runc/overlayfs | 25 | `b5b98c32` | 272 | 10 (5) | 12 (6) | 7 | 12 | 5.953 | 1.025 | `jMzfFdYI` |
| Kata-QEMU/overlayfs | 25 | `b5b98c32` | 278 | 1 (10) | 18 (26) | 27 | 18 | 21.701 | 1.078 | `Y5MYnQWG` |
| Firecracker/devmapper | 25 | `b5b98c32` | 238 | 2 (12) | 24 (28) | 29 | 24 | 22.972 | 1.036 | `kxGGunxZ` |

Each devmapper pilot matched the installed guest pool and two active cache snapshots. Each 100-Pod run covered 200 distinct active snapshots in thirteen measured batches. The 25-Pod run covered 50 in four batches. The [QEMU/devmapper checks](projects/kata-isolation.md#startup-comparison) matched 512 threads to 100 delegated sandbox scopes, 5–9 per sandbox. These samples cover checks after timing. Continuous membership remains unproved.

Both Jobs were deleted by UID in every pilot. Cleanup confirmed the absence of three measured process generations per Pod for runc and two for Kata. At 25 Pods the final native batch covered five runc Pods or one Kata Pod. These runc pilots read each application and pause process separately after timing.

One UUID lookup failed during each teardown. It concerned the worker for the 100-Pod runc and QEMU/devmapper cases and the controller for the other five. The departing base also triggered a failed lookup for QEMU/devmapper and 25-Pod runc. Immediate rechecks confirmed each UUID absent. In the 25-Pod runc pilot an interrupted neighbor query on node2 returned the same three records on immediate retry. Each pilot passed all eleven host checks. Twelve stale address entries per run matched the test guests and expired before fresh four-host clearance.

The runc VMs requested `host-model` and ran with a custom CPU model. All Kata runs used `host-passthrough`, tracing and Jaeger. QEMU/devmapper used a different accounting policy. Images, cache durations and source revisions also differ across the study. The 100-Pod QEMU/overlayfs and Firecracker observation intervals overlap relative to submission. These single pilots cannot isolate runtime or storage effects or establish scientific qualification.

#### Two-worker startup

Each node2 pilot used a controller and two workers. All three guests had six pinned vCPUs and 32 GiB each for 50 Pods per worker or four pinned vCPUs and 16 GiB each for 25. Each worker completed one cache Pod. The measured Jobs requested a 120- or 60-second sleep respectively. The [clock observers](projects/kata-isolation.md#two-worker-capture) ran only in the 100-Pod cases.

| Runtime and storage | Pods | Source | Commands | First Running count (poll) | Last incomplete count (poll) | All Running (poll) | Ready in first Job read | Elapsed (s) | Poll width (s) | Pilot |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| runc/overlayfs | 100 | `b50df5d6` | 470 | 1 (8) | 76 (15) | 16 | 88 | 13.797 | 1.191 | `faHxFvBT` |
| Kata-QEMU/overlayfs | 100 | `b50df5d6` | 404 | 1 (10) | 88 (46) | 47 | 88 | 40.261 | 1.156 | `inLs70vG` |
| Firecracker/devmapper | 100 | `aac245fa` | 447 | 1 (18) | 98 (49) | 50 | 100 | 42.501 | 1.119 | `DLxNecnQ` |
| Kata-QEMU/devmapper | 100 | `aac245fa` | 484 | 1 (33) | 98 (56) | 57 | 98 | 48.344 | 1.113 | `ScHWcZud` |
| runc/overlayfs | 50 | `aac245fa` | 410 | 5 (8) | 27 (9) | 10 | 27 | 8.515 | 1.505 | `UsDBoUep` |
| Kata-QEMU/overlayfs | 50 | `aac245fa` | 363 | 1 (6) | 46 (29) | 30 | 46 | 24.223 | 1.078 | `kx8M198J` |
| Firecracker/devmapper | 50 | `aac245fa` | 385 | 2 (14) | 47 (31) | 32 | 48 | 26.605 | 1.470 | `6NZyGo9X` |

On `b50df5d6`, Firecracker/devmapper stopped before measurement. On `vm_3`, `unattended-upgr` held the dpkg frontend lock during Docker installation. Teardown succeeded. The immediate postflight bind to port 15300 failed. A separate check confirmed the port free, inputs unchanged and guests gone after four-host clearance (`development/kata/r07-start-strong-kata-fc-devmapper-w2-20261220.bGwrWtJQ/failed-install-release.json`). The fresh `aac245fa` run passed after the [Docker install change](../roles/resource_manager/docker_setup/tasks/main.yml). Successful guest recaps do not reveal whether the install needed a retry.

All seven completed pilots deleted the warmup and measured Jobs with UID preconditions. Cleanup confirmed three process generations absent per runc Pod and two per Kata Pod. Each devmapper worker showed two active cache snapshots and, after timing, 100 distinct active snapshots at 50 Pods or 50 at 25 Pods. QEMU/devmapper matched 503 threads to the 100 measured sandbox scopes, 5–6 per sandbox. These are point observations.

After VM teardown, immediate rechecks resolved 13 failed UUID lookups. During the 50-Pod QEMU run, node2 reported an interrupted neighbor dump. A fresh query returned the same four IP and MAC pairs within 35 ms. Each pilot passed all eleven host checks. All 16 stale address entries per pilot matched the test guests and expired before fresh four-host clearance.

[Figures 5.2–5.5](projects/kata-isolation.md#two-worker-startup-breakdowns) used the same four strong two-worker runs as the startup reader. Across 1,805 commands the reader matched 400 Pod identities to their initial application logs and 2,000 kubelet markers. All 300 Kata Pods had current T0–T4 trace inputs. The last of 100 initial log records fell within 12.73–12.84, 39.45–39.56, 41.53–41.64 and 46.92–47.03 s of submission for runc, QEMU/overlayfs, Firecracker and QEMU/devmapper respectively. The four PDFs and analysis matched byte for byte with reversed inputs (`development/kata/r07-breakdowns-aac245fa.lBzs0uMl/`). Trace times remain separate from owner and worker clocks. The two observers may affect timing.

On one worker QEMU/devmapper took 5.391 s longer than QEMU/overlayfs and 4.727 s longer than Firecracker/devmapper. With two workers the differences were 8.083 and 5.843 s respectively. The [published breakdowns](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=35) describe about 53, 28 and 38 s for these three configurations. Compare their order with the observed full Running lists. The endpoints need not coincide. Only QEMU/devmapper used `sandbox_cgroup_only=true`. Single runs with different accounting cannot isolate either storage or hypervisor effects.

#### Four-worker startup

All four attempts on node2 used a controller and four workers with four pinned vCPUs and 16 GiB each. Each worker completed one cache Pod before submission and received 25 measured Pods with a 60-second sleep. The owner timed the first full Running list. Each full list also showed 100 Ready. See [parallel checks after timing](projects/kata-isolation.md#startup-comparison).

| Runtime and storage | Checks | Source | Commands | First Running count (poll) | Last incomplete count (poll) | All Running (poll) | Ready in first Job read | Elapsed (s) | Poll width (s) | Pilot |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| runc/overlayfs | Serial | `a9aedba0` | 498 | 1 (5) | 70 (11) | 12 | 100 | 10.772 | 1.275 | `jkavGfJ5` |
| Kata-QEMU/overlayfs | Serial | `a9aedba0` | 515 | 1 (10) | 99 (38) | 39 | 99 | Held | Held | `OP2Vd3fI` |
| Kata-QEMU/overlayfs | Parallel | `5aaafa44` | 531 | 3 (12) | 81 (31) | 32 | 89 | 29.109 | 1.611 | `KSaG6ZTD` |
| Firecracker/devmapper | Parallel | `5aaafa44` | 568 | 1 (15) | 97 (36) | 37 | 100 | 32.225 | 1.171 | `w4nEFZiN` |

Both QEMU Jobs reported 100 Ready on the second read. In the serial attempt Job read 377 reported 21 succeeded and 79 active. Replay withheld the measurement. The repeat still had 100 active and Ready at read 374. File timestamps suggest about 32.8 s for the 40 worker commands between receipts 318 and 358 in the first attempt and 8.8 s between 301 and 341 in the repeat. These are diagnostic estimates. The pilots establish no causal effect.

The runc replay checked task groups of 20, 20 and 10 per worker. Firecracker still had 100 active and Ready at Job read 411. The private archive check verified 116 software queries in total and matched each worker’s devmapper pool to its guest UUID. Each pool showed two active snapshots during warmup and 50 distinct active snapshots during measured checks. Each worker processed three batches of eight Pods and one final Pod.

All attempts removed both Jobs by UID, confirmed 300 runc or 200 Kata process generations absent and passed VM teardown. Two UUID lookups failed on departure in each of the first three attempts and three in the Firecracker attempt. Immediate rechecks confirmed absence. All 24 stale address entries per attempt matched the test guests and expired before fresh four-host clearance.

### R07 memory pilots

Each node2 [pilot](projects/kata-isolation.md#memory-comparison) used a fresh controller and worker with eight pinned vCPUs and 64 GiB each. After the 30-second warmup, each window supplied eleven `MemFree` readings. The same 100 owned Ready Pod objects bracketed the loaded window. The three background Pod summaries were unchanged across all four reads in each run. The signed estimate includes whole-worker effects. Tables 5.1 and 7.1 use the unrounded differences between the sums of both windows. Independent calculations with exact fractions confirmed both percentages. Find each directory under `development/kata/` by its suffix.

| Runtime and storage | Source | Commands | MiB per Ready Pod | % of runc | First empty API poll | Remaining sandboxes / stopped containers | First clear CRI poll | Pilot |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| runc/overlayfs | `0cbfdac4` | 481 | +8.923 | | 14 | 100 / 8 | 30 | `HzrCTs5I` |
| Kata-QEMU/overlayfs | `550f675a` | 223 | +138.993 | 1,557.65 | 2 | 100 / 0 | 4 | `hqn5K5cn` |
| Firecracker/devmapper | `550f675a` | 381 | +134.931 | 1,512.13 | 2 | 98 / 31 | 32 | `mPxFqVIz` |

Cleanup polls start at one after deletion of the measured Job. Counts come from the CRI inventories in the first poll with no matching Job or Pods. Cleanup verified the absence of 200 tasks and 100 shims for runc, and 100 VMMs and 100 shims for each Kata run. All thirteen Firecracker batches matched the installed guest pool with 200 distinct active snapshots.

In each run the node2 observer recorded one failed lookup of a departing guest UUID. The immediate recheck excluded that UUID. VM teardown and four-host rechecks passed after twelve stale entries per run matched the test guests and expired. Node-reported software versions and physical core assignments matched. The runc VMs requested `host-model` and ran with a custom CPU model. Both Kata runs used `host-passthrough`, tracing and Jaeger. Single runs at different revisions cannot isolate runtime effects or establish scientific qualification.

[Replay](../tests/unit/test_mem_usage_replay.py) verified 1,085 commands including cleanup. The [table reader](projects/kata-isolation.md#memory-results) reproduced both CSVs and their analysis byte for byte with reversed inputs (`development/kata/r07-memory-tables-b16f4bfd.bSN70n2v/`). Firecracker’s pilot estimate was 2.9% below QEMU’s. The rounded [published values](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=37) put it 11.2% below QEMU (135 versus 152 MiB). The published runc value was 10 MiB.

### R07 CPU pilots

These [CPU pilots](projects/kata-isolation.md#cpu-pilot) on node2 used two vCPUs on the controller and each worker. The one-worker labels share a single pilot per runtime. All five runc pilots used the same generator as both Kata groups. Keep the [four-vCPU case](projects/kata-isolation.md#cpu-comparison) separate.

Elapsed time runs from submission to the first successful Job and Pod check on the Continuum owner clock. Poll width reaches back to the start of the last incomplete check. Gaps count apparent breaks between reported worker or Pod CPU windows. The last column identifies the private directory under `development/kata/` by suffix.

| Runtime | Workers | Pods per worker | Source | Elapsed (s) | Poll width (s) | Gaps | Pilot |
| --- | ---: | ---: | --- | ---: | ---: | ---: | --- |
| runc | 1 | 8 | `8726066a` | 68.566 | 3.938 | 9 | `RviZ3dH1` |
| runc | 2 | 4 | `8726066a` | 66.481 | 3.733 | 4 | `3xAiRNL2` |
| runc | 2 | 8 | `8726066a` | 68.756 | 4.053 | 26 | `dKmezgEk` |
| runc | 4 | 2 | `8726066a` | 65.424 | 4.327 | 10 | `tZwZbnhT` |
| runc | 4 | 8 | `8726066a` | 69.129 | 4.783 | 33 | `NZhx06kI` |
| Kata-QEMU | 1 | 8 | `3f774140` | 82.321 | 3.914 | 7 | `ivsOjirS` |
| Kata-QEMU | 2 | 4 | `3f774140` | 73.343 | 3.809 | 10 | `mpVGLh7h` |
| Kata-QEMU | 2 | 8 | `3f774140` | 83.627 | 3.959 | 22 | `Ap3XEt86` |
| Kata-QEMU | 4 | 2 | `3f774140` | 70.261 | 4.344 | 19 | `1hURAgFj` |
| Kata-QEMU | 4 | 8 | `3f774140` | 94.208 | 4.470 | 33 | `usPffNJK` |
| Firecracker | 1 | 8 | `b593f04e` | 84.674 | 3.467 | 8 | `BLNavNTJ` |
| Firecracker | 2 | 4 | `b593f04e` | 72.460 | 3.902 | 8 | `mPBWq6xp` |
| Firecracker | 2 | 8 | `b593f04e` | 88.724 | 3.874 | 17 | `tHBKM7HE` |
| Firecracker | 4 | 2 | `b593f04e` | 70.912 | 5.869 | 12 | `qQ0K2UE6` |
| Firecracker | 4 | 8 | `b593f04e` | 95.377 | 4.617 | 44 | `wk9wxE6p` |

For Kata, 35 QEMU and 34 Firecracker batches covered 144 measured and 26 warmup Pods. The reader checked 170 active snapshots per runtime, VM and vCPU descriptors and four Jaeger inspections per worker against the same node’s system UUID. The ten runs contributed 5,272 ledger entries and 165 samples. Those entries include the batch calls. Inside them the workers executed 510 QEMU and 1,292 Firecracker subcommands.

All 216 measured Pods finished. Each had 2–4 distinct CPU observations. The final scrapes lacked all 216 Pod values. Across 480 Pod and 202 worker transitions with advancing timestamps, 232 Pod and 30 worker windows showed apparent gaps. Allowing each endpoint to fall anywhere in its reported second leaves a positive minimum gap for 11 worker transitions and none for Pods. At `NZhx06kI`, one Pod had two readings in the same reported second with windows differing by 500 ms. Continuous coverage remains unproved.

During the Jobs, the owner timed 224 sample queries including validation and retries and 540 individual worker counter reads. Together these intervals occupied 37.2–55.1% of the observed duration on runc, 37.1–55.1% on Kata-QEMU and 38.3–57.7% on Firecracker. Their effect on the workload is unknown. The final poll took 0.543–0.939 s. Whole-worker counters bracketed each Job by at most 1.190 s before submission and 0.959 s after observed completion. They include other activity on the VM.

[Physical placement](../modules/infrastructure/qemu/cpu_affinity.py) matched twice per run on the same host boot, with separate physical cores and full vCPU quotas. The runc VMs requested `host-model` and reported `Cascadelake-Server`. Kata used `host-passthrough` and Jaeger. CPU modes, tracing, source revisions, observation time and one run per case limit comparisons. Private `development/kata/r07-cpu-observations-8726066a.ZVjEnPkJ/` binds each source, archive, run ID and measurement.

Workload cleanup, VM teardown, all eleven host checks and four-host rechecks passed. Preserve the earlier rejected checks. At `mPBWq6xp` the first recheck failed the timestamp test. Later surveys waited 250 ms before applying the same checks. Stale ARP entries matched the observed VM addresses and were absent on recheck.

The separate two-worker Kata-QEMU run at `3253d35f` (`arkLQfIT`) used four pinned cores at full quota and 16 GiB on each VM. After two warmups all eight measured Pods finished, four per worker. Elapsed time was 68.625 s with a 3.694 s poll width. There were 25 missing Pod readings including all eight terminal values and 13 apparent Pod gaps. Placement, cleanup, teardown and four-host rechecks passed. The generated input differed from `mpVGLh7h` only in core counts. Software pins and reported guest versions matched. These single runs at different revisions cannot isolate the effect of core count.

Earlier runc runs remain separate. `FPvXuYnD` used a different protocol and flat counter fields. `j3ckRL3a` and `17vhAyr5` lacked `reported_gap_ns` for eleven and eighteen gaps respectively. `QZ7rU5Mh` and `kmjCZ074` passed native replay with equivalent settings, different YAML bytes and no recorded live CPU model.

[Retries](../tests/unit/test_stress_runtime.py) retained 38 incomplete NodeMetrics replies with 83 missing worker entries. At 16 and 32 Kata-QEMU Pods, the longest apparent worker gaps (23.844 and 36.855 s) affected workers present in every reply of those sequences. At 32 Firecracker Pods, commands 315–329 returned only the controller. Sample 3 took 20.638 s including Pod checks and the largest apparent worker gap reached 37.632 s. At 16 Pods, all 17 node lists were complete but the worker gap still reached 11.784 s. The cause remains open.

The one-worker Kata-QEMU [grouped reads](../tests/unit/test_stress_kata.py) bound one Pod then seven. The owner clock put the two API reads around the seven-Pod group 14.265–16.962 s apart. With seven sequential bindings on `496901e5` (`VvNrf1ZO`), this interval was 54.638–57.366 s. All eight Pods completed there but only five had CPU values. These intervals include other work. Keep that run and the controller-only response at `f7276d15` (`uLCDP5sw`) on hold.

The [CPU reader](projects/kata-isolation.md#cpu-results) verified 216 Node reports and reproduced 18 durations and six weak-scaling percentages. Figures 5.8, 5.9 and 7.2 and source data matched byte for byte with reversed inputs (`development/kata/r07-cpu-figures-828c02eb.iiRwEvvo/`). The later catalog change affected only its digest in the analysis.

The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=38) reports 4–15% longer strong CPU durations for Kata than runc and roughly constant weak durations. At one worker our observed QEMU and Firecracker durations exceeded runc by 20.1% and 23.5%. At two and four workers those differences ranged from 7.4% to 10.3%. From one to four workers the weak durations increased by 0.8% for runc, 14.4% for QEMU and 12.6% for Firecracker. These comparisons use observed endpoints. Poll widths do not quantify run-to-run variation.

Exclude two Kata-QEMU attempts despite CLI success. The two-worker observer reported an interrupted dump (`FqWyHF19`). The four-worker observer stopped during teardown (`bgNx1VOB`). Keep runc holds for the unbracketed completion (`g67JzsCg`), conflicting timestamps (`ALUJFbkk`), interrupted observation (`mhbMMogE`) and rejected `943ms` window (`EO0Cphrf`). [Duration tests](../tests/unit/test_stress_metrics.py) cover millisecond windows. Six archived runs matched 93 observations and 62 gaps (`AUCwvu8n`).

### R07 capacity pilots

The [thesis](https://atlarge-research.com/pdfs/2023-asklavos-msc_thesis.pdf#page=39) describes a 110-Pod ceiling. Each [attempt](projects/kata-isolation.md#capacity-observation) requested 1,000 Pods on one 128-GiB Kata-QEMU/overlayfs worker. Flannel, kube-proxy and Metrics Server occupied three of the 110 slots. The peaks below occurred at different polls. At the final poll 893 unassigned Pods had scheduler slot events in each run. Setup warnings disqualified all four attempts.

| Source | Commands | Peak Running with CRI | Peak Pending | Last Pending | Last unassigned | Pods with setup warnings | Workload cleanup |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `49214b7` | 215 | 106 | 933 | 894 | 893 | 29 | Failed |
| `49214b7` | 211 | 107 | 914 | 893 | 893 | 21 | Failed |
| `3253d35f` | 237 | 107 | 948 | 893 | 893 | 39 | Passed |
| `aac245fa` | 219 | 107 | 914 | 893 | 893 | 21 | Passed |

[Paired UID checks](../tests/unit/test_kata_capacity.py) and the [moved reader](projects/kata-isolation.md#check-a-moved-capacity-result) keep late warnings and missing cleanup evidence visible. Across 24 polls, 109 Pods had vsock timeouts (28, 21, 39 and 21). Each warning first appeared in poll two. All 109 Pods first matched a Running container in both the API and CRI in poll three. The reported warning and Started timestamps differed by 13–32 s. One other Pod in the first run had a deadline error with no observed start. See `development/kata/r07-capacity-joins-aac245fa.KLh4VPEf/` for the event and cleanup checks.

On `3253d35f` the worker spanned two sockets. On `aac245fa` the launcher restricted its own CPU set and its descendants. Both live checks placed the controller on cores 0–7 and the worker on 10–17, each on one socket. Timeouts persisted. These runs cannot isolate the effect of placement or establish a cause.

During cleanup, 121, 133, 119 and 129 previously unassigned Pods appeared on the worker in API lists. The first two runs ended with 42 and 70 sandboxes (`development/kata/r07-capacity-inspect-8726066a.AQ3sI2yb/`). When the API first showed neither the Job nor its Pods, the third run still had 73 sandboxes and 24 containers. The fourth had 160 sandboxes and 69 containers. File times put full absence about 64 and 43 s later. Replay verified 32 and 27 cleanup polls. Separate host checks confirmed VM teardown and four-host clearance (`development/kata/r07-capacity-w1-p1000-20261219.fdpR56oh/` and `development/kata/r07-capacity-w1-p1000-20261220.KobZ93Xd/`).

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

Nine [shim/Wasmer](../projects/wasm-memory/r12-shim-wasmer-pods400.yaml) runs on node2 failed before binding all 400 original Pods. All nine verified absence of the captured process generations. Workload cleanup failed for the remaining Pods. VM teardown and four-host rechecks passed. See `readback/held-terminal.json` for the first seven runs and `readback-terminal.json` for the last two.

| Revision | Starts | Process absences | First incomplete batch | Private run |
| --- | ---: | ---: | --- | --- |
| `ede7982` | 56 | 112 | 24 Pods, SSH timeout. Only the request and empty streams survived. The ledger lacked arguments and status. | `r12-shim-wasmer-400-20261216.1EexCadU` |
| `6516bbc` | 1 | 2 | 21 Pods, 150 successful native replies but seven empty application logs at first read. Replay of 269 commands reproduced the rejection. | `r12-shim-wasmer-400-20261216.MEBrGNVc` |
| `dc26eb1` | 81 | 162 | 21 Pods, command 63 timed out after 35 s with empty streams. | `r12-shim-wasmer-400-20261216.1nMb8cS2` |
| `dc26eb1` | 63 | 126 | 3 Pods, command 53 timed out after 20 s with empty streams. Replay verified the preceding 24 bindings from the same API list. | `r12-shim-wasmer-400-20261216.GFWwOsS5` |
| `23b4f8d` | 136 | 272 | 24 Pods, command 81 timed out after 35 s on the foreground connection. | `r12-shim-wasmer-400-20261216.oEH0XMfn` |
| `23b4f8d` | 239 | 478 | 4 Pods, command 93 timed out after 20 s on the foreground connection. Replay verified the preceding 72 bindings from the same API list. | `r12-shim-wasmer-400-20261216.DT8YyqlD` |
| `7dec362` | 20 | 40 | 18 Pods, command 49 returned zero with 129 replies. Log eight was empty. The other 17 had both frames. | `r12-shim-wasmer-400-20261217.jwqatOsF` |
| `c42a232e` | 62 | 124 | 18 Pods, command 65 timed out after 35 s with empty streams and no remote exit status. | `r12-shim-wasmer-400-20261218.p6789Fsq` |
| `5d1079bc` | 64 | 128 | 22 Pods, command 65 timed out after 35 s with empty streams and no remote exit status. | `r12-shim-wasmer-400-20261218.UtjPd3sf` |

In `GFWwOsS5`, `observer/pressure.jsonl` has 64 worker samples. Runnable tasks peaked at 2,944. Across the 19 intervals when the latest command file stayed `command-0053.stdin`, CPU pressure was 87% (`some`) and CPU idle time averaged 2.9%. The [Wasmer 4.1.2 task manager](https://github.com/wasmerio/wasmer/blob/v4.1.2/lib/wasix/src/runtime/task_manager/tokio.rs#L53-L71) requests 800 pool threads if it sees all eight vCPUs. The samples establish neither the active code path nor the timeout cause.

Neither foreground timeout retained a remote exit or any output. In `DT8YyqlD` the last API list had 243 Running Pods and 242 running applications. The first bound application had already exited with code zero. The separate `observer/pressure.jsonl` and `observer/inspection.txt` cover 167 samples. Runnable tasks peaked at 30,464. Matching worker boot, host PID and start ticks linked 152 observations to 106 bound applications. Each scan retained up to eight processes with the highest thread counts above 128. Of those applications, 105 reached at least 800 threads in a sample. Another 81 observations had no verified match. In the last 16 samples the Python child was in state `D` and gained one CPU tick over 16.17 seconds. The blocked call remains unknown.

In `jwqatOsF`, worker wall stamps for logs seven and eight differed by 26.53 s. The worker returned without a traceback. Replay rejected the third batch after saving both empty files and left 380 Pods unverified. Neither a later start nor the cause of the earlier timeouts is established. `observer/analysis-inputs.json` pins the inputs for the private sample and batch comparisons. Replay the three foreground runs at their recorded revisions.

In `p6789Fsq`, replay checked 212 commands. Of 883 worker samples, 198 matched ten Python processes across the ten earlier binding requests. Four used the same grouped program as command 65. All 328 arrivals labeled `command-0065.stdin` lacked a match. Their worker sample starts spanned 34.913 s. The filename records the latest file at receipt. It cannot establish whether the worker began that command or why it timed out.

In `UtjPd3sf`, replay checked 211 commands. The local SSH client reached the end of each of seven earlier binding requests, four with the same grouped program. For command 65 all 661 matched reads of the file position in `observer/ingress.jsonl` showed offset zero for the 4,204-byte request. Sample starts spanned 34.964 s with gaps below 90 ms. The next lookup returned `vanished` about 50 ms later. Of 904 worker samples, all 334 arrivals labeled `command-0065.stdin` lacked a matching Python process. The unsampled tail, authentication, delivery, worker execution and cause remain unknown.

The bounded investigation stopped after two of at most three additional attempts. Keeping one connection open had already yielded two timeouts and one incomplete log. The observations support no distinct correction within the original workload and deadlines.

[crun/Python](../projects/wasm-memory/r12-crun-python-pods400.yaml) verified 361 bindings on `ede7982`. The next 24 applications logged their starts. In the subsequent containerd list, four had stopped with unchanged PIDs and one was absent. All 24 sandbox tasks were running. Replay reproduced the batch rejection and verified 1,083 process absences. Workload cleanup failed for 39 unverified Pods. VM teardown and the four-host recheck passed. See `r12-crun-python-400-20261216.wErBJar6/readback/held-terminal.json`.

The crun/Python repeat on node2 at `7679744` used grouped route checks. Replay verified 370 commands, 400 original starts and zero-exit completions and absence of 1,200 process generations. Workload cleanup, VM teardown and the four-host recheck passed. See `r12-crun-python-400-20261216.aITLAWfe/readback/readback-terminal.json`.

### Integration and release

After representative pilots, finish SCOPE and LAYOUT, then TESTS through CUT before the [node4 maintenance checkpoint](development/rework_milestone_release_plan.md#3-core-versus-modules).

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **TESTS** | Stable feature paths | Partial · Shared fixtures and separate [project suites](../tests/unit/project_cases/) retained regression coverage, including [resolver](../tests/unit/test_resolved_experiment.py) and [gateway](../tests/unit/test_qemu_generator.py) failures. At `9b53cf3d`, 1,082 tests in 39 mapped suites reached 107/109 named functions in process. The host runner invokes one in a subprocess. The legacy manager entry point is mocked. See `development/tests/retirement-9b53cf3d.weSt28Vk`. Independent review confirmed the coverage manifest and release wording checker could retire. Discovery retained all 3,056 test IDs outside the two retired suites. Only their five dedicated tests were removed. The [audit](../scripts/test/static_audit.py) retains combined discovery, links and lint. [Candidate checks](../tests/unit/test_check_results.py) reject missing, extra or failed required checks even with updated digests. [Testing guidance](guides/operational_testing_strategy.md#where-checks-belong) distinguishes runtime checks, project verification, regression tests and temporary diagnostics. | Review changed claims against native evidence. Before freeze, review where each substantial check belongs. Check which failures remain possible and what else reliably detects them. Identify temporary diagnostics, duplicate checks and intermediate checks to remove or move to tests. Reassess dependencies, lint scope and proportional review with the maintainer. |
| **RUNNER** | Native receipts | Partial · [Launch and replay](../scripts/test/check_results.py) reject failed and unreachable hosts on either stream despite a zero exit and valid receipt. Six local Ansible scenarios passed 48 runner and 18 native checks. [Scoped guest plays](../infrastructure/ansible.py) require a complete recap and log only its host outcomes on success. Eight local Ansible Core 2.21.6 cases distinguished complete plays and reconciled base rescues from missing hosts, ignored failures, software rescues and nonzero exits. The Focal rerun matched the four base recaps as a group to native output. The three software recaps covered the five expected host rows. The two Kubernetes plays share a host set, so recaps alone cannot distinguish them. [Shared selections](../scripts/test/support/scenarios.py) matched 41 wrapper comparisons. [Indexed results](../scripts/test/support/result_files.py) matched 1,053 legacy files and refused 153 unavailable files. [Candidate checks](../tests/unit/test_check_results.py) required the same extended audit on all twelve executions. All four image cases admitted private ports with compatible locks. Classification launch and replay rejected six substitutions across targets, pins, ports and repositories. Standalone benchmark audits rejected repeated or reordered legs and changes to any of four predecessor files in private copies of the verified Focal chain. | Verify [both physical passes](guides/smoke_runner_isolation.md#candidate-evidence) on one clean candidate. Keep failed-run inspection and pruning safeguards intact. |
| **MANUAL** | Stable CLI, HOST pilot, SCOPE | Partial · At `45df4694` node4 passed clean Python 3.12, collection and [template](guides/developer_walkthrough.md) checks. A clone’s MAC first appeared at the base address (`development/manual/manual-one-20261218.qsbOghYD/`). At `27c0f6eb` cold and warm Jammy boots on node2 passed guest Python, address and teardown checks with distinct UUIDs, boot IDs and host keys. A bitmap error limited disk inspection of the warm clone. SSH confirmed its address (`development/manual/manual-clean-20261218.TGKvPivp/` and `manual-warm-20261218.4Z9d0mHm/`, first copy held in `manual-warm-20261218.m4o8C4bT/`). The [walkthrough](guides/developer_walkthrough.md#resume-image-classification) verified both private archives. At `c7c90129` the Focal chain lacked saved software recaps (`development/manual/manual-retain-20261218.xBgDCHAM/`). At `8ebc3f7a` all three legs on node2 preserved guest identities, matched predecessor locks and states and passed standalone replay with the expected guest recaps. Replay verified 30 images sent, processed and returned. The reader excluded 26 negative one-way samples, leaving four nonnegative values and no timing claim. Cleanup and teardown passed. Two untimed `virsh` lookup failures concerned departing guest UUIDs confirmed absent on recheck. All four hosts observed the five expected IP/MAC pairs and retained 12 protected domains (`development/manual/manual-retain-20261218.6mc6E6QH/`). | Ship the essential [1.0 manual](README.md) before freeze. From a clean checkout using only that manual, verify installation, prerequisites, examples, configuration, first run, results, resume, cleanup and diagnosis. Show module extension, project reproduction and supported limits. |
| **CUT** | SCOPE, LAYOUT, TESTS, RUNNER, MANUAL and retained paths | Partial · Archived CFG rejection checked. Legacy consumers remain. | Complete the reviewed simplification before freeze. Demonstrate that relevant failures still surface at the same boundary. Preserve safety, final outcomes, cleanup, regression coverage and scientific validity. Resolve 119 port and seven archive conditions, including replication scripts. Retire the [old network reader](../scripts/test/verify_network_profiles.py) once historical consumers close. Verify clean imports, single CLI, Ansible, builds, retired input rejection, project index, bundled and external digest-pinned proofs, placement, portable results, diagnosed failure and zero unaccounted paths. |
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
