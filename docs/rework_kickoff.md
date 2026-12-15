# Continuum rework plan

## Current position

BR23 replaces the old framework on `main` with one modular execution path and a bounded set of working research and teaching workflows. The ordinary CLI runs real cases. Integration, scientific qualification and release acceptance remain open. No candidate is frozen. The development evidence below reaches `8373ad2`. Check the current diff, source and worktree before using it.

**Next development task on resumption — WASM-STUDY, crun/WAMR startup at 400 Pods.** Read the [held run](rework_release_handoff.md#wamr400-startup-hold), [startup procedure](projects/wasm-memory.md#wamr-startup-at-400-pods), [case](../projects/wasm-memory/r12-crun-wamr-pods400.yaml) and [collector](../modules/benchmarks/wasm_memory/runtime.py). Compare `_STARTUP_GROUPS` and the last two successful 400-Pod observers with the WAMR path. Check which work can safely be batched before a short-lived process disappears. Keep engine-specific identity and final census checks. The failure does not establish why the process disappeared.

Start offline with `python3 -m unittest tests.unit.test_wasm_startup_native tests.unit.test_wasm_memory_runtime`. Review a bounded plan including the original failure and rejection tests for missing, stale or substituted processes. A fresh authorized pilot must bind every current Pod, native runtime and start, verify all 400 completions, replay raw evidence and demonstrate guest cleanup and outer teardown separately. Never reuse a previous allocation. Follow [host admission](smoke_runner_isolation.md#canonical-multi-host-admission).

**Maintainer dependencies.** Escalate blocked scientific cases, missing capacity, changed claims and removals outside the exact approvals with evidence and options. Confirm account and allocation authority before teaching runs. Publication, the node4 maintenance pause and final merge each have a separate decision point in the [release policy](rework_milestone_release_plan.md). This plan conveys no live or external authority.

## Agreed merge scope

Keep the common contracts small enough for a new module to join through discovery. Ship only dependency-closed capabilities needed by the selected users, studies and lessons. Prove them through the ordinary CLI, including an independently sourced workload. Leave the tree usable from a clean checkout. Preserve historical sources and attribution without shipping obsolete execution paths. [Engineering principles](rework_plan_stack.md) · [Case and figure contracts](reproduction_inventory.md#br23-projects-and-case-manifest) · [Certification matrix](release_certification_matrix.md)

### Retained module manifest

| Layer | Required coverage |
| --- | --- |
| Infrastructure | QEMU/libvirt locally and on scheduled workers, SSH, pinning, registry staging, owner-local caches, heterogeneous same-tier guests, retained resume and owned deletion. Shared guest networking covers directed traffic control, netperf and Mahimahi. |
| Software | Kubernetes, KubeEdge, KubeControl, kube_kata, Docker/Mosquitto endpoint runtime, software-free runs, opt-in Prometheus/Grafana, Knative Serving and ingress, selected Wasm handlers and classroom MPI Operator. Use explicit paired endpoints for Mist. |
| Benchmarks | Bundled and external workloads, ordinary and Knative image classification, signal classification, translation, Columbo trace, Kata startup, capacity, memory and CPU stress, Wasm startup and memory. |
| Assets and projects | Target `applications/` for first-party workloads and builds. Keep studies, typed DSL and teaching cases and analysis under `projects/`. Move remaining legacy assets only with their consumers, provenance and build checks. |

## Implementation packets

Work serially in the order below. Resume the active problem first. Revisit earlier dependencies when a consumer exposes a gap. A prerequisite names the capability needed to start development. Every selected path must still pass integration and exact-source verification. The implementation and evidence columns deliberately separate available code from demonstrated behavior. A hold stays attached to its original run even after a successful retry.

### Scope and framework

| Packet | Needs | Implementation | Development evidence | Remaining proof |
| --- | --- | --- | --- | --- |
| **SCOPE** | Agreed scope | [Inventory](configuration_inventory.md#preserved-evidence-and-refresh-requirement) maps 257 historical dispositions and 35 certification rows. | Source and path readbacks cover the conditional 419 plus 11 addendum paths. | Reconcile every shipped experiment, profile, template, project, fixture and exclusion with live consumers, case ownership, capacity and reachable pins. Prove replacements even for absent paths. |
| **CFG** | SCOPE contract | [Typed composition](configuration_restructuring_design.md#71-br23-configuration-and-module-cutover) and module discovery implemented. | Offline resolution and real CLI cases exercise the three documents. | Recheck deterministic add/remove without core edits for all three kinds, read-only options, defaults, assignment, selectors and unknown, duplicate or missing dependencies. |
| **RUN** | CFG | [Owned planner and CLI](runtime_execution_pipeline.md), per-VM identities and retained locks wired. | Same-tier pairs, cold/warm QEMU and retained continuations exercised. | Recheck heterogeneous specs through placement, defaults through image choice and replay, phase rejection, incompatible resume, credential, cache and teardown isolation. |
| **IMAGE** | CFG descriptors | [Recipes and registry](runtime_execution_pipeline.md#br23-workload-image-release) bind licensed flowers, model and workload pins. | Cold A3/B3 classification builds and private role builds have scoped evidence. | Close every selected build, acquisition and license check. Reject cache mismatches, qualify exact digests before freeze and obtain separate upload authority for `redplanet00` and public cold-pull proof. |
| **BENCH** | RUN, IMAGE | [One scoped procedure and portable bundle](runtime_execution_pipeline.md#br23-benchmark-procedure-and-results) in use. | Offline readers and native replay exercised. | Verify moved-bundle readback, invalid input, missing data and cleanup outcomes independently. Complete both integrated workload proofs at CUT. |
| **LAYOUT** | CFG, RUN, BENCH | [Offline tests and live tools](operational_testing_strategy.md#agreed-testing-changes) separated. | The offline audit covers combined discovery. [Operational verification](smoke_runner_isolation.md#candidate-evidence) reads saved results directly. | Compare collected IDs and skips, suite catalog, readers and audit after moves. Retire handwritten coverage checks only after reviewing equivalent retained behavior tests. |

### Platform and shared workload paths

| Packet | Needs | Implementation | Development evidence | Remaining proof |
| --- | --- | --- | --- | --- |
| **SOFT** | RUN | [Scoped software plans](software_module_architecture_plan.md) and Ansible roles active. | Kubernetes, KubeEdge, endpoints and four-guest monitoring pilots. | Check assignments, readiness, software-free path and exact retained monitoring case with controller capability, revisions, both services, owned forwards and SSH hints. |
| **HOST** | RUN, SOFT | [Python 3.12 and Ansible launcher](smoke_runner_isolation.md), Focal default and pinned Jammy guests. | Package and cgroup-v2 pilots, Jammy Kubernetes and Knative. Node4 still needs upgrade. | Prove actual executables, managed interpreters, package tasks, workloads and COURSE images on the 22.04 host baseline. Refresh after maintenance. |
| **LINK** | RUN identities | Directed [guest links](reproduction_inventory.md#selected-figure-restoration) implemented. | Ordinary 4g and asymmetric endpoint pair passed on `3e46b3f`. | Compare both directions of native policy and measured netperf with the effective plan on final paths. |
| **VISION** | BENCH, SOFT, LINK, IMAGE | [Classification](applications/image_classification.md) supports cloud, edge, local and paired endpoints. | MQTT, local and multi-pair runs including ten Mist pairs. | Verify all placements, unequal pair specs, broker readiness, pins, link settings, latency provenance and exact outcomes. |
| **SIGNAL-FIXTURE** | Approved mirror | [PlantSounds recipe](projects/edgeless-signal.md) and offline model prepared. | Balanced 32-sample fixture, fitted model and reference predictions tested. | Recheck mirror checksum, plant separation, sample identities, preprocessing, model, terms and reproducibility. |
| **FAAS** | SOFT, BENCH, VISION, SIGNAL-FIXTURE | [Knative stack](reproduction_inventory.md#knative-serverless-qualification-for-br23) replaces OpenFaaS. | Smallest worker, eight-endpoint load, signal and two-host retained pilots passed. | Verify ingress, endpoint, image closure, predictions, achieved rates, replica behavior and effective policy per case. Reserve the seven-VM gate for ACCEPT. |

### Research projects

| Packet | Needs | Implementation | Development evidence | Remaining proof |
| --- | --- | --- | --- | --- |
| **COL-ART** | Recovered archive, IMAGE | [Instrumented Kubernetes](columbo_on_continuum.md#br23-instrumented-kubernetes) source, patch and toolchain pinned. | Clean derivative build and component checks. | Verify acquisition off the personal mount, bad-artifact rejection, archive and image identities, distinct stock and shared Kata pins. |
| **COL-RUN** | COL-ART, BENCH, SOFT | [R03 call_1](projects/columbo.md) and trace reader implemented. | Strict six-event replay on `ca46e11`. | Repeat clean-cache case with all six finite current-Pod times and bounds, annotated output, readiness and cleanup. |
| **KATA** | SOFT, COL-ART, BENCH | [R04](kube_kata_on_continuum.md) startup, two hypervisors and resource observers. | Devmapper reboot pilots and 100-Pod QEMU/overlayfs repeats. Latest repeat bounded 47/48 producer values. | Resolve clock and producer gaps. Verify runc, both hypervisors, nested KVM, guest-owned storage, retry, independent R04 traces, four CSV families and teardown. |
| **WASM-RT** | SOFT, BENCH, IMAGE | [Nine arms](reproduction_inventory.md#r12-webassembly-paper) implemented on the runc/overlayfs cohort. | All nine ten-Pod startup pilots passed. | Verify each engine, shim and Python control independently with pinned native identities. Check worker memory, slots, CNI and cache isolation at density. |
| **WASM-STUDY** | WASM-RT, BENCH | [R12](#r12-coverage) has 21 startup and eight memory inputs. | 18/27 startup passes, three holds. Discrete memory pilots only. | Resolve holds and six missing inputs, qualify concurrent membership, both memory sources, startup timing and cleanup. Regenerate Figures 3–10. |
| **STRESS** | KATA, BENCH, IMAGE | [Timed Jobs](reproduction_inventory.md#cpu-stress-benchmark) and sampling implemented. | Eight-Pod runc pilot with separate warmup. | Extend to Kata. Verify explicit completions, runtime, placement, submission through completion, baseline and CPU coverage through last completion, scoped cleanup. |
| **KATA-STUDY** | KATA, STRESS, capacity | [R07 catalog](kube_kata_on_continuum.md#br23-thesis-reproduction) has 42 cases, partial runnable coverage. | CPU pilot and two held 1,000-Pod attempts. | Complete startup and CPU strong/weak scaling, matched devmapper and two-worker breakdowns, memory at 100, capacity attribution and cleanup, analysis, figures and tables. |
| **REPLAY** | LINK, HOST | [Guest replay](reproduction_inventory.md#cellular-trace-replay) and custom pair supported. | Five presets and supplied traces exercised on selected routes. | Close directional cloud and edge coverage, independent core delays, management bypass, failure cleanup, build and trace identities. |
| **TRANSLATE** | BENCH, SOFT, REPLAY, IMAGE | [R14 comparison](projects/cellular-network.md) implemented. | Standard and Verizon LTE functional runs. | Verify 53 ordered requests per arm, expected outputs, exact counts, timing and teardown. Original thesis equivalence remains unproved. |
| **FAST** | VISION, FAAS for Figure 7 | [R01 catalog and readers](projects/fastcontinuum-2023.md) available. | Figure 4 cloud pilot. Figure 6 has 17/55 passes, 38 pending including prepared 40 ms at one CPU. | Complete four placements, nine scaling, 55 latency/resource and twelve Knative cases. Resolve clock limitations and regenerate Figures 4–7 within scope. |
| **CCGRID** | VISION, reservations | [R02 cases and model](projects/ccgrid-2023.md) partially exercised. | Figure 6 Mist and edge-small pilots. Four Figure 8 inputs replay, qualification held. | Reserve both 51-guest shapes. Run four deployments three times each, nine scaling cases and normalized heatmap. Share only identical protocols. Regenerate Figures 6–8. |
| **DSL** | CFG, VISION | [R05 TypeScript emitter](projects/typed-dsl.md) project-local. | Emitted CLI example passed on `647c3f7`. | Compare with independent canonical plan, exercise type and semantic failures and rerun. |
| **SIGNAL-RUN** | SIGNAL-FIXTURE, BENCH, FAAS | [R06 HTTP inference](projects/edgeless-signal.md) integrated. | `29e14ae` matched 32/32 predictions and 24/32 dataset labels. | Verify ordered identities, offline agreement, separate label accuracy, rates, timings and teardown. |
| **COURSE** | HOST pilot, SOFT | [Prepared import](qemu_cache_contract.md) and owner overlays implemented. | Earlier paired accounts exercised. Updated Focal donor sealed, profiles checked offline. | Verify approved same-host accounts with current seed, login, owner cache hits, overlays, fresh keys, both SSH hops and first allocation stability. |
| **MPI** | COURSE, LINK, IMAGE | [Pinned lesson](projects/mpi-classroom.md) and Operator available. | Distributed and shaped development runs on `063e4e4`. | Verify student single-VM, distributed and delay/jitter runs, rank placement, results, times, rule and Job cleanup and continued peer access. |

### R12 coverage

| Startup arm | 10 | 100 | 400 |
| --- | --- | --- | --- |
| crun/WAMR | Pass | Pass | Hold |
| crun/Wasmtime | Pass | Pass | Pass |
| crun/Wasmer, crun/Python, shim/Wasmtime, shim/Wasmer | Pass | Pass | Missing |
| crun/WasmEdge, shim/WasmEdge | Pass | Hold | Missing |
| runc/Python | Pass | Pass | Pass |

“Missing” means no maintained startup input. The latest Wasmtime and runc/Python runs each completed 400 Pods but peaked at 386 and 363 sampled Running respectively. Neither establishes simultaneous occupancy. Memory inputs cover WAMR and runc/Python at all three densities plus crun/Wasmtime and crun/WasmEdge at ten. Require separate qualified measurements and fresh plots.

### Integration and release

| Packet | Needs | Implementation | Development evidence | Remaining proof |
| --- | --- | --- | --- | --- |
| **CUT** | SCOPE conditions, LAYOUT and all retained paths | Ordinary CLI active, legacy and adapter removal partial. | Archived CFG rejection and [walkthrough](developer_walkthrough.md) checks. | Resolve 119 port and seven archive conditions. Verify clean imports, single CLI, Ansible, builds, retired input rejection, project index, bundled and external digest-pinned proofs, placement, portable results, diagnosed failure and zero unaccounted paths. |
| **ACCEPT** | CUT, pins, reviewed protocols, confirmed maintenance and upgraded-host proof | [Acceptance sequence](rework_milestone_release_plan.md#5-exact-candidate-acceptance) defined. | No frozen passes. | Freeze clean SHA. Audit and lint, two complete operational passes, remaining live gates and full studies, then retained Knative last. Inspect raw results and actual cleanup or retention. |
| **RELEASE** | ACCEPT | [Claim inventory](release_certification_matrix.md) retained. | Historical rows only. See `docs/release_certification_matrix.md`. | Review exact delta, sources, inventories, backlog, figures, pins, authorized publication and cold pulls, Git storage, receipts and limitations independently. Request explicit maintainer decision. |

### Lean first-slice sequence

Prove the smallest representative case through normal tools. Check the real target once, build or resolve pinned inputs, run the ordinary CLI, inspect outputs and ownership, and diagnose the first failed boundary. Earlier bespoke permission and report chains delayed the build without demonstrating functionality. Add an observer only for a specific missing fact. Preserve product admission, trust and state checks.

### What the evidence supports

Development passes are bounded to their sources. Scientific qualification additionally requires a declared protocol, comparable measurements, complete coverage, uncertainty and reproducible analysis. Before CUT, supply runnable cases, pilot evidence, fixture-tested readers rejecting failed or missing inputs and full-run protocols. At ACCEPT regenerate selected outputs from exact candidate run IDs and explain deviations. A source change restarts exact-source gates.

## After merge or preserved for later selection

- **Documentation simplification is a separate task after merge.** Retire temporary migration plans, cutover inventories and acceptance instructions once their evidence obligations are discharged. Preserve useful development guidance, source pins, notices, lessons and factual receipts. Build the permanent framework manual and revisit public presentation then.
- Restore bare metal, GCP and AWS individually through scoped PRs with configuration, tests, guidance and proof. GCP enables remaining FAST Figure 4 comparisons. Requalify guest routing for each provider. Preserve the smaller GCP artifact and ARM for later selection.
- Qualify 24.04 hosts, mixed 22.04/24.04 operation and separately rebuilt 24.04 guest and course images. Wider studies, extra profiles and timing beyond approved measurements need new scope.
- Port the live closed-loop digital twin, Scaphandre/EScheduler thesis and local/cloud/edge offloading lesson separately. Discuss OpenCraft. Preserve [unassigned work](reproduction_inventory.md#deferred-and-historical-dispositions) and [branch sources](rework_plan_stack.md#br23-branch-dispositions).
- Revisit [issue 24](https://github.com/atlarge-research/continuum/issues/24) where KubeEdge duplicates prerequisites. Prioritize [optional interfaces](rework_plan_stack.md#optional-post-merge-ideas) only from demonstrated needs. Database, generalized recovery, scheduler redesign and package hub proposals stay retired.

## Local artifacts outside the tracked documentation

Keep session notes under ignored `.superpowers/sdd/<plan-name>/`. A clone omits local scratch, private evidence and VM storage. On node4, `/mnt/sdc/continuum_migration_evidence/` holds migration records and `/mnt/sdc/continuum_smoke/` holds runtime data. Even temporary files may be pinned. Keep `$CODEX_HOME` settings, authentication, sessions and caches outside repository cleanup. Record durable locators and exact sources in the [handoff](rework_release_handoff.md). Apply the [retention review](smoke_runner_isolation.md#artifact-retention-review) before any cleanup.
