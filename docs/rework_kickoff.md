# Continuum rework plan

## Current position

BR23 replaces the old framework on `main` with one modular execution path and a bounded set of working research and teaching workflows. The ordinary CLI runs real cases. Integration, scientific qualification and release acceptance remain open. No candidate is frozen. Framework results cover work through `8373ad2`. Check the current diff, source and worktree before using it.

**Next task · WASM-STUDY · crun/WAMR startup at 400 Pods**

Read the [held run](development/rework_release_handoff.md#wamr400-startup-hold), [startup procedure](projects/wasm-memory.md#wamr-startup-at-400-pods), [case](../projects/wasm-memory/r12-crun-wamr-pods400.yaml) and [collector](../modules/benchmarks/wasm_memory/runtime.py). Compare `_STARTUP_GROUPS` and the last two successful 400-Pod observers with the WAMR path. Check which work can safely be batched before a short-lived process disappears. Keep engine-specific identity and final census checks. The failure does not establish why the process disappeared.

Start offline with `python3 -m unittest tests.unit.test_wasm_startup_native tests.unit.test_wasm_memory_runtime`. Review a bounded plan including the original failure and rejection tests for missing, stale or substituted processes. A fresh authorized pilot must bind every current Pod, native runtime and start, verify all 400 completions, replay raw evidence and demonstrate guest cleanup and outer teardown separately. Never reuse a previous allocation. Follow [host admission](guides/smoke_runner_isolation.md#canonical-multi-host-admission).

**Maintainer dependencies.** Escalate blocked scientific cases, missing capacity, changed claims and removals outside the exact approvals with evidence and options. Confirm account and allocation authority before teaching runs. Publication, the node4 maintenance pause and final merge each have a separate decision point in the [release policy](development/rework_milestone_release_plan.md). This plan conveys no live or external authority.

## Agreed merge scope

Keep the common contracts small enough for a new module to join through discovery. Ship only dependency-closed capabilities needed by the selected users, studies and lessons. Prove them through the ordinary CLI, including an independently sourced workload. Leave the tree usable from a clean checkout. Preserve historical sources and attribution without shipping obsolete execution paths. [Engineering principles](development/rework_plan_stack.md) · [Case and figure contracts](development/reproduction_inventory.md#br23-projects-and-case-manifest)

### Continuum 1.0 in one repository

- **Framework** — Core coordinates reusable infrastructure, software and benchmark modules. Discovery, planning and execution must work without importing project or development code.
- **Research and teaching** — Studies and lessons in `projects/` own their cases, protocols and analysis. They run the ordinary CLI and read saved results.
- **Development** — `tests/` and `scripts/test/` exercise the same interfaces. Automate repetitive work and safeguards against costly mistakes.

Apply these boundaries to new work. Use the existing [cutover](#integration-and-release) walkthrough to verify that a standalone experiment runs without project or development imports.

### Retained module manifest

| Layer | Required coverage |
| --- | --- |
| Infrastructure | QEMU/libvirt locally and on scheduled workers, SSH, pinning, registry staging, owner-local caches, heterogeneous same-tier guests, retained resume and owned deletion. Shared guest networking covers directed traffic control, netperf and Mahimahi. |
| Software | Kubernetes, KubeEdge, KubeControl, kube_kata, Docker/Mosquitto endpoint runtime, software-free runs, opt-in Prometheus/Grafana, Knative Serving and ingress, selected Wasm handlers and classroom MPI Operator. Use explicit paired endpoints for Mist. |
| Benchmarks | Bundled and external workloads, ordinary and Knative image classification, signal classification, translation, Columbo trace, Kata startup, capacity, memory and CPU stress, Wasm startup and memory. |
| Assets and projects | Target `applications/` for first-party workloads and builds. Keep studies, typed DSL and teaching cases and analysis under `projects/`. Move remaining legacy assets only with their consumers, provenance and build checks. |

## Implementation packets

Work serially in the order below. Resume the active problem first. Revisit earlier dependencies when a consumer exposes a gap. A prerequisite names the capability needed to start development. Every selected path must still pass integration and exact-source verification. **✓** means the named development check passed. **Partial** means coverage remains incomplete. **Hold** means a specific result failed or lacks proof. **Pending** means the gate has yet to run. Replace a row’s result when it changes. Preserve failed attempts privately.

### Scope and framework

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **SCOPE** | Agreed scope | Partial · [Inventory](development/configuration_inventory.md#preserved-evidence-and-refresh-requirement) covers 257 dispositions, 35 historical claims and readbacks of the conditional 419 + 11 paths. | Reconcile every shipped experiment, profile, template, project, fixture and exclusion with live consumers, case ownership, capacity and reachable pins. Prove replacements even for absent paths. |
| **CFG** | SCOPE contract | ✓ [Typed composition](architecture/configuration_restructuring_design.md#71-br23-configuration-and-module-cutover) resolved three documents offline and through the CLI. | Recheck deterministic add/remove without core edits for all three kinds, read-only options, defaults, assignment, selectors and unknown, duplicate or missing dependencies. |
| **RUN** | CFG | ✓ [Planner and CLI](architecture/runtime_execution_pipeline.md) exercised same-tier pairs, cold/warm QEMU and retained locks. | Recheck heterogeneous specs through placement, defaults through image choice and replay, phase rejection, incompatible resume, credential, cache and teardown isolation. |
| **IMAGE** | CFG descriptors | ✓ [Cold A3/B3 builds](architecture/runtime_execution_pipeline.md#br23-workload-image-release) matched role manifests for the pinned flower workload. Private builds only. | Close every selected build, acquisition and license check. Reject cache mismatches, qualify exact digests before freeze and obtain separate upload authority for `redplanet00` and public cold-pull proof. |
| **BENCH** | RUN, IMAGE | ✓ [Scoped procedures and portable bundles](architecture/runtime_execution_pipeline.md#br23-benchmark-procedure-and-results) exercised offline readback and native replay. | Verify moved-bundle readback, invalid input, missing data and cleanup outcomes independently. Complete both integrated workload proofs at CUT. |
| **LAYOUT** | CFG, RUN, BENCH | ✓ All 77 [suite selection and study tests](guides/operational_testing_strategy.md#offline-development) affected by the history cleanup passed without Git objects. Four [runner suites](guides/smoke_runner_isolation.md#scenarios-and-retained-results) use composed inputs and native receipts. [Live acceptance](guides/smoke_runner_isolation.md#candidate-evidence) remains open. | Move shared code out of `projects.columbo` so framework modules no longer import it. Verify the full offline suite with only the current revision available. Preserve suite selections and native success and failure tests. Review equivalent coverage before retiring the executable coverage guard. |

### Platform and shared workload paths

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **SOFT** | RUN | ✓ [Software plans and roles](architecture/software_module_architecture_plan.md) ran Kubernetes, KubeEdge, endpoints and four-guest monitoring pilots. | Check assignments, readiness, software-free path and exact retained monitoring case with controller capability, revisions, both services, owned forwards and SSH hints. |
| **HOST** | RUN, SOFT | Partial · [Python 3.12 and Ansible](guides/smoke_runner_isolation.md) exercised package, cgroup-v2 and Jammy Kubernetes/Knative paths. Node4 upgrade pending. | Prove actual executables, managed interpreters, package tasks, workloads and COURSE images on the 22.04 host baseline. Refresh after maintenance. |
| **LINK** | RUN identities | ✓ [Directed links](development/reproduction_inventory.md#selected-figure-restoration) passed ordinary 4g and asymmetric endpoint-pair tests on `3e46b3f`. | Compare both directions of native policy and measured netperf with the effective plan on final paths. |
| **VISION** | BENCH, SOFT, LINK, IMAGE | ✓ [Classification](applications/image_classification.md) ran MQTT, local and paired pilots including ten Mist pairs. | Verify all placements, unequal pair specs, broker readiness, pins, link settings, latency provenance and exact outcomes. |
| **SIGNAL-FIXTURE** | Approved mirror | ✓ [PlantSounds](projects/edgeless-signal.md) tested a balanced 32-sample fixture, fitted model and reference predictions offline. | Recheck mirror checksum, plant separation, sample identities, preprocessing, model, terms and reproducibility. |
| **FAAS** | SOFT, BENCH, VISION, SIGNAL-FIXTURE | ✓ [Knative](development/reproduction_inventory.md#knative-serverless-qualification-for-br23) passed smallest-worker, eight-endpoint, signal and two-host retained pilots. | Verify ingress, endpoint, image closure, predictions, achieved rates, replica behavior and effective policy per case. Reserve the seven-VM gate for ACCEPT. |

### Research projects

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **COL-ART** | Recovered archive, IMAGE | ✓ [Instrumented Kubernetes](projects/columbo_on_continuum.md#br23-instrumented-kubernetes) rebuilt from pinned source, patch and compiler. Component checks passed. | Verify acquisition off the personal mount, bad-artifact rejection, archive and image identities, distinct stock and shared Kata pins. |
| **COL-RUN** | COL-ART, BENCH, SOFT | ✓ [R03 call_1](projects/columbo.md) replayed six bounded events on `ca46e11`. | Repeat clean-cache case with all six finite current-Pod times and bounds, annotated output, readiness and cleanup. |
| **KATA** | SOFT, COL-ART, BENCH | Partial · [R04](projects/kube_kata_on_continuum.md) exercised devmapper reboot and 100-Pod QEMU/overlayfs. Repeat bounded 47/48 producer values. | Resolve clock and producer gaps. Verify runc, both hypervisors, nested KVM, guest-owned storage, retry, independent R04 traces, four CSV families and teardown. |
| **WASM-RT** | SOFT, BENCH, IMAGE | ✓ [All nine R12 arms](development/reproduction_inventory.md#r12-webassembly-paper) passed ten-Pod startup on the runc/overlayfs cohort. | Verify each engine, shim and Python control independently with pinned native identities. Check worker memory, slots, CNI and cache isolation at density. |
| **WASM-STUDY** (active) | WASM-RT, BENCH | **Hold** · [R12](#r12-coverage) has 18/27 startup passes, three holds and eight discrete memory inputs. WAMR400 verified zero completions. | Resolve holds and six missing inputs, qualify concurrent membership, both memory sources, startup timing and cleanup. Regenerate Figures 3–10. |
| **STRESS** | KATA, BENCH, IMAGE | ✓ [Timed Jobs](development/reproduction_inventory.md#cpu-stress-benchmark) measured eight runc Pods after separate warmup. | Extend to Kata. Verify explicit completions, runtime, placement, submission through completion, baseline and CPU coverage through last completion, scoped cleanup. |
| **KATA-STUDY** | KATA, STRESS, capacity | Hold · [R07](projects/kube_kata_on_continuum.md#br23-thesis-reproduction) catalogs 42 cases. CPU pilot ran. Both 1,000-Pod attempts failed. | Complete startup and CPU strong/weak scaling, matched devmapper and two-worker breakdowns, memory at 100, capacity attribution and cleanup, analysis, figures and tables. |
| **REPLAY** | LINK, HOST | ✓ [Guest replay](development/reproduction_inventory.md#cellular-trace-replay) exercised five presets and supplied traces on selected routes. | Close directional cloud and edge coverage, independent core delays, management bypass, failure cleanup, build and trace identities. |
| **TRANSLATE** | BENCH, SOFT, REPLAY, IMAGE | ✓ [R14](projects/cellular-network.md) ran functional standard and Verizon LTE comparisons. | Verify 53 ordered requests per arm, expected outputs, exact counts, timing and teardown. Original thesis equivalence remains unproved. |
| **FAST** | VISION, FAAS for Figure 7 | Partial · [R01](projects/fastcontinuum-2023.md) ran a Figure 4 cloud pilot and 17/55 Figure 6 cases. The 40 ms one-CPU preparation is offline. | Complete four placements, nine scaling, 55 latency/resource and twelve Knative cases. Resolve clock limitations and regenerate Figures 4–7 within scope. |
| **CCGRID** | VISION, reservations | Partial · [R02](projects/ccgrid-2023.md) ran Figure 6 Mist and edge-small pilots. Four Figure 8 inputs replayed with qualification held. | Reserve both 51-guest shapes. Run four deployments three times each, nine scaling cases and normalized heatmap. Share only identical protocols. Regenerate Figures 6–8. |
| **DSL** | CFG, VISION | ✓ [R05 TypeScript emitter](projects/typed-dsl.md) produced a working CLI example on `647c3f7`. | Repeat independent plan comparison, type and semantic rejection checks and the emitted run. |
| **SIGNAL-RUN** | SIGNAL-FIXTURE, BENCH, FAAS | ✓ [R06 HTTP inference](projects/edgeless-signal.md) matched 32/32 predictions and 24/32 labels on `29e14ae`. | Verify ordered identities, offline agreement, separate label accuracy, rates, timings and teardown. |
| **COURSE** | HOST pilot, SOFT | Partial · [Prepared import](architecture/qemu_cache_contract.md) exercised earlier paired accounts. Updated Focal donor sealed, profiles checked offline. | Verify approved same-host accounts with current seed, login, owner cache hits, overlays, fresh keys, both SSH hops and first allocation stability. |
| **MPI** | COURSE, LINK, IMAGE | ✓ [MPI Operator lesson](projects/mpi-classroom.md) ran distributed and shaped cases on `063e4e4`. | Verify student single-VM, distributed and delay/jitter runs, rank placement, results, times, rule and Job cleanup and continued peer access. |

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

| Packet | Needs | Result so far | Remaining proof |
| --- | --- | --- | --- |
| **CUT** | SCOPE conditions, LAYOUT and all retained paths | Partial · Archived CFG rejection and [walkthrough](guides/developer_walkthrough.md) checked. Legacy consumers remain. | Resolve 119 port and seven archive conditions. Verify clean imports, single CLI, Ansible, builds, retired input rejection, project index, bundled and external digest-pinned proofs, placement, portable results, diagnosed failure and zero unaccounted paths. |
| **ACCEPT** | CUT, pins, reviewed protocols, confirmed maintenance and upgraded-host proof | Pending · [Acceptance](development/rework_milestone_release_plan.md#5-exact-candidate-acceptance) has no frozen passes. | Freeze clean SHA. Audit and lint, two complete operational passes, remaining live gates and full studies, then retained Knative last. Inspect raw results and actual cleanup or retention. |
| **RELEASE** | ACCEPT | Pending · [Historical coverage](development/configuration_inventory.md#historical-coverage) preserved. No candidate review. | Review exact delta, sources, inventories, backlog, figures, pins, authorized publication and cold pulls, Git storage, receipts and limitations independently. Request explicit maintainer decision. |

### Starting a task

Prove the smallest representative case through normal tools. Check the real target once, build or resolve pinned inputs, run the ordinary CLI, inspect outputs and ownership, and diagnose the first failed boundary. Add an observer only for a specific missing fact. Preserve product admission, trust and state checks.

### What the evidence supports

Compare historical sources when resolving [migration decisions](development/configuration_inventory.md) and during required source reviews. Retire each migration check when its purpose is fulfilled. Keep source pins, attribution and regression tests for current behavior.

Development passes are bounded to their sources. Scientific qualification additionally requires a declared protocol, comparable measurements, complete coverage, uncertainty and reproducible analysis. Before CUT, supply runnable cases, pilot evidence, fixture-tested readers rejecting failed or missing inputs and full-run protocols. At ACCEPT regenerate selected outputs from exact candidate run IDs and explain deviations. A source change restarts exact-source gates.

## After merge or preserved for later selection

- **Documentation simplification is a separate task after merge.** Retire temporary migration plans, cutover inventories and acceptance instructions once their evidence obligations are discharged. Preserve useful development guidance, source pins, notices, lessons and factual receipts. Build the permanent framework manual and revisit public presentation then.
- Restore bare metal, GCP and AWS individually through scoped PRs with configuration, tests, guidance and proof. GCP enables remaining FAST Figure 4 comparisons. Requalify guest routing for each provider. Preserve the smaller GCP artifact and ARM for later selection.
- Qualify 24.04 hosts, mixed 22.04/24.04 operation and separately rebuilt 24.04 guest and course images. Wider studies, extra profiles and timing beyond approved measurements need new scope.
- Port the live closed-loop digital twin, Scaphandre/EScheduler thesis and local/cloud/edge offloading lesson separately. Discuss OpenCraft. Preserve [unassigned work](development/reproduction_inventory.md#deferred-and-historical-dispositions) and [branch sources](development/rework_plan_stack.md#br23-branch-dispositions).
- Revisit [issue 24](https://github.com/atlarge-research/continuum/issues/24) where KubeEdge duplicates prerequisites. Prioritize [optional interfaces](development/rework_plan_stack.md#optional-post-merge-ideas) only from demonstrated needs. Database, generalized recovery, scheduler redesign and package hub proposals stay retired.

## Private results

Update the matching row in place with the check, result and limit. Keep raw inputs, source revision, commands, outputs and failures outside Git. For new runs use a private sibling such as `~/continuum-evidence/development/<area>/<run-id>/`, `acceptance/<revision>/<run-id>/` or `research/<project>/<case>/<run-id>/`. Preserve canonical paths for readback. Keep existing node4 archives and runtime data under `/mnt/sdc/continuum_migration_evidence/` and `/mnt/sdc/continuum_smoke/` at their recorded paths. Follow the [retention review](guides/smoke_runner_isolation.md#artifact-retention-review) before any cleanup. The [engineering lessons](development/rework_release_handoff.md) identify durable sources.
