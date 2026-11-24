# Runtime Execution Pipeline

Optional provider-owned CRI profile processing preserves the existing software boundaries. Kubernetes preflight admits the exact bounded manifest/artifact/qualification graph before base-recipe construction and Regctl/QEMU effects. Its prepare callback independently copies verified bytes into existing private scratch and authenticates the prior stock guest service without mutation. All preparations and inventories still finish before playbooks. The software-only profile action stages and validates the complete cohort, publishes its content-addressed directory and then its separate service drop-in, restarts containerd once and verifies actual process/config/CRI identity before kubeadm. These filesystem publications and service operations form separate commit points.

The stock `/etc/containerd/config.toml`, `/var/lib/containerd` and containerd.io 1.7.27 package stay intact when a profile selects its private config/root/state. Partial activation is preserved as uncertain with finite provider receipts. Automatic restoration, restart retries, path adoption and implicit repair are disabled. Read-only retained verification requires the complete matching committed receipt and current guest/base/file/link/service/socket/handler observations. The initially empty source approval list blocks real profiles pending independent native qualification, and offline tests confer no functional profile, named-handler, CPU-pinning, 400-pod or figure acceptance.

The [rework plan](rework_kickoff.md) sets release scope and the [certification matrix](release_certification_matrix.md) records factual evidence. Ordinary execution uses infrastructure → software → benchmark, one installed benchmark procedure and three composed documents. QEMU resume requires the same revision, base path, topology and software contract. Cross-commit resume, arbitrary software replacement and concurrent shared-base-path runs are unsupported. Use one active Continuum invocation per Unix account per physical host, even across base paths. Same-application parameter sweeps remain candidate-only. The canonical coordinator is `modules/pilot_execution.py`, with QEMU execution in `modules/infrastructure/qemu/runtime.py`, software actions in `modules/software/phase_execution.py` and selected runtimes through `modules/runtime_dispatch.py`. Legacy call-trace references below remain prior implementation context pending the remaining CUT work; ordinary entry does not dispatch through them.

This document describes the runtime execution pipeline that Continuum follows for YAML-driven runs, and ties each phase to the code that currently owns it.

The earlier Ansible restructuring phases are documented separately as a historical record. [Ansible restructuring](ansible_restructuring_design.md)

## 1. Purpose

Use this document when you need to answer:

1. what happens between `python3 continuum.py <experiment>.yaml` and the final run output,
2. which artifacts are produced at each runtime phase boundary,
3. where operational smoke tests should assert success or failure,
4. how phase resume maps to the actual control flow.

## 2. Runtime Phase Model

Continuum's runtime pipeline currently has five practical phases:

0. bootstrap and planning,
1. infrastructure deployment,
2. software deployment,
3. benchmark/application execution,
4. artifact capture, state persistence, and optional teardown.

The user-visible `run.targets` values map to phases 1 to 3, but phase 0 and phase 4 are real execution boundaries and matter for both correctness and operational testing.

## 3. Phase 0: Bootstrap And Planning

### Scope

This phase happens before any VM provisioning or Ansible execution.

It covers:

1. YAML loading and profile composition,
2. schema validation and default materialization,
3. selector resolution and dependency/constraint checks,
4. module loading and runtime option validation,
5. deterministic planner snapshot construction,
6. runtime target gating,
7. resolved experiment lock writing with the resume contract used by later state checks.

### Primary code surfaces

1. `continuum.py`
2. `input/configuration/resolve_experiment.py`
3. `input/configuration/descriptor_discovery.py`
4. `resource_manager/owned_plan.py`
5. `input/configuration/resolved_lock.py`
6. `modules/pilot_execution.py`

### Inputs

1. experiment YAML,
2. environment profile YAML,
3. software profile YAML,
4. local runtime environment needed for provider/module loading.

Ordinary CLI execution now uses the canonical coordinator, resolved experiment and prepared lock without `CONTINUUM_PILOT_ADMISSION` or a legacy fallback. The [bounded CUT contract](rework_kickoff.md#integration-and-release) retains three-document composition, explicit provider allocation/placement/transports, observed and guarded host identities, consumed local tool/asset verification and internal registry limits. The venv invocation path remains separate from resolved/hash executable identity. Use a dedicated workspace and separate private `--output-dir`, preserving lock/state, image and ownership checks. Cache-only reuse and locator-sensitive cache fingerprints remain unresolved CUT parity work. Runner summaries use `canonical-v3` composed-input bindings; historical `canonical-v2` admitted-path evidence remains attributed to its original source and workflow. This implementation supplies no new physical or full CUT acceptance.

### Outputs

1. immutable `ResolvedExperiment`,
2. ordered owned execution plan,
3. canonical `PreparedLock` bytes and resume fingerprint,
4. invocation-local `experiment_lock.json` and observed `invocation.json`; confirmed phase publication updates `<base_path>/.continuum/experiment_lock.json` and the separate deployment state.

### Failure classes

1. schema/key/type/default violations,
2. selector resolution or scope conflicts,
3. dependency/capability errors,
4. invalid provider/module option contracts,
5. invalid runtime target or resume-state prerequisites for the requested phases.

### Operational success evidence

1. composed configuration resolves successfully,
2. lock file is written,
3. the regenerated owned plan and canonical lock match the resolved inputs,
4. resume contract is stable across compatible retained phases,
5. runtime target resolution reports the expected executable phases.

## 4. Phase 1: Infrastructure Deployment

### Scope

This phase is responsible for turning normalized infrastructure intent into real machines, IPs, registry state, and optional network emulation.

### Primary code surfaces

1. `continuum.py` -> `infrastructure.start(config)`
2. `infrastructure/infrastructure.py`
3. `infrastructure/image_registry.py`
4. provider modules under `infrastructure/<provider>/`
5. `infrastructure/network.py`
6. `infrastructure/state.py`

### Responsibilities

1. physical-machine discovery and scheduling,
2. cleanup of old VMs and temp data,
3. `.continuum` workspace preparation,
4. VM naming and IP assignment,
5. required image resolution and local registry setup,
6. provider-side provisioning,
7. optional network emulation,
8. optional netperf collection,
9. infrastructure state persistence.

### Outputs

1. live machine inventory,
2. SSH/IP materialized in runtime config,
3. optional local registry content,
4. optional network-validation NDJSON results under `<base_path>/.continuum/logs/network_validation/`,
5. schema-v2 state file at `<base_path>/.continuum/state.json` with `phase_completed=infrastructure` and matching `resume_contract`.

### Operational success evidence

1. `machines` is non-empty,
2. SSH targets exist in config/state,
3. provider resources are reachable,
4. network emulation or netperf artifacts appear when requested,
5. phase state file is written atomically with schema and resume-contract metadata.

## 5. Phase 2: Software Deployment

### Scope

This phase installs and configures the orchestrator and addon modules through the centralized software planner boundary.

### Primary code surfaces

1. `continuum.py` -> `resource_manager.start(runner)`
2. `resource_manager/resource_manager.py`
3. `resource_manager/plans.py`
4. resource-manager modules under `resource_manager/`
5. `playbooks/resource_manager/`
6. `infrastructure/state.py`

### Responsibilities

1. derive ordered software plan entries,
2. execute RM/addon playbooks through the shared runner,
3. enforce endpoint-runtime placement gating,
4. run resource-manager post-phase hooks,
5. persist software-phase resume state.

The implemented hooks are resource-manager `build_phase_plan(config)` and optional `post_phase_hook(runner)`, with centralized addon entries and shared `PlanEntry` dispatch. See `docs/software_module_architecture_plan.md` §7–§9 for the current adapter contract, its fixed execution order and snapshot fields, distinguished from proposed module APIs.

### Outputs

1. installed orchestrator/addon software,
2. software execution order and assignment metadata already captured in `planner_snapshot`,
3. schema-v2 state file with `phase_completed=software`.

### Operational success evidence

1. all software plan entries execute successfully,
2. no direct module start path bypasses centralized planner execution,
3. post-phase hook completes,
4. state file advances from `infrastructure` to `software` without changing the resume contract.

## 6. Phase 3: Benchmark/Application Execution

### Scope

This phase launches benchmark workload logic and waits for completion.

### Current status

Application execution is now reachable for YAML runs. Phase D role consolidation moved benchmark launch and completion behavior under application-owned helpers and roles. `run.targets: application` no longer stops at runtime-target resolution and no longer silently skips when a runnable application module is missing.

### Primary code surfaces

1. `continuum.py` -> `application.start(runner)`
2. `application/application.py`
3. application modules under `application/`
4. `application/runtime_helpers.py`
5. application roles under `roles/application/`

### Responsibilities

1. deploy workers/endpoints/functions,
2. wait for benchmark completion,
3. collect raw worker and endpoint output,
4. convert raw output into metrics,
5. format final benchmark results.

### Operational success evidence

1. benchmark deployment starts on the intended platform,
2. worker and endpoint outputs are collected,
3. benchmark metrics are formatted without runtime fallback aliases,
4. state file advances to `phase_completed=application`,
5. host-backed benchmark smoke completes on the intended resume path with lightweight application-leg result evidence visible in stdout and in structured benchmark metric artifacts under `<base_path>/.continuum/logs/benchmark/`.

### BR23 benchmark procedure and results

The admitted normal entry supports a benchmark-only continuation from an intentionally retained software-complete local QEMU deployment. It accepts the successful stock infrastructure-to-software leg or a fresh infrastructure-plus-software leg and requires the same source revision, base path, topology and software contract. The selected installed benchmark validates its own scope, and every selected software owner must support retained verification. Current owner support covers the exact four-VM stock Kubernetes classification case and the endpoint ordinary workload. Core verifies the current guest Python identities, while software owners check installed services, configured versions, assigned nodes and image identities without preparing or reinstalling software. Historical registry processes and scratch directories can already be closed, but the exact predecessor lock, state and successful software evidence must remain available.

Each continuation durably starts one separate benchmark attempt before staging benchmark images or launching its workload. Existing software attempt receipts retain their formats and paths. Both delete policies close temporary registry and forwarding resources before final guest identity checks. Requested deletion then destroys only the still-exact owned domains under the held guard, including after workload or final-check failures. A failure before the durable attempt preserves the retained guests. Any incomplete attempt blocks replay, and completion requires verified workload cleanup, state publication, final identities and the requested teardown or deliberate retention. The portable result records the delete policy, independent failures and copied predecessor and current verification evidence. Offline fixtures establish these source contracts. Physical acceptance still requires the normal first slice on the approved Ubuntu 22.04 allocation with newly qualified licensed flower inputs, followed by the retained three-leg workflow on that exact source and deployment.

The agreed target is one benchmark procedure per benchmark run and a portable result directory. The procedure is the final execution phase after infrastructure and software. It may deploy several workload components, drive traffic and collect several measurements. Bundled workload assets live in `applications/`. A project can supply its own assets or point to a pinned upstream workload. The benchmark module in `modules/benchmarks/` owns the procedure. A project under `projects/<study>/` runs cases through the CLI and produces cross-run analysis, tables and figures from saved results. The preceding sections describe current behavior.

The proposed first procedure for ordinary runs executes a finite workload and reports the observed outcome, workload logs and available start, readiness and completion timings. Include CPU and memory observations when the selected runtime exposes measurements attributable to the workload. Label their source, scope, units and sampling window. A missing observation is unavailable, and a required measurement missing from a study case makes its data incomplete. Use a procedure-defined measurement window for a service that has no natural completion. Specialized procedures keep workload-specific checks and outputs such as classification throughput and latency or instrumented startup traces. Extract common lifecycle and collection code where retained procedures use the same semantics.

#### Implementation sketch

1. **Resolve one procedure and its inputs.** Use the [configuration and module contract](configuration_restructuring_design.md#71-br23-configuration-and-module-cutover) to bind a locally registered benchmark and validate its module-owned workload options before provisioning. A proposed YAML shape is one `benchmark` mapping with `id`, `type`, `assign_to`, optional namespaced `tags` and `config`, with workload inputs under `config`. An ordinary run selects its procedure explicitly. The first external path accepts a digest-pinned OCI image. Feed that reference through the verified image requirements and launch path using module-declared inputs so each new image can be used without editing a central catalog. Add asset forms when a procedure needs them, such as checked project manifests with pinned image identities. Resolve source-relative inputs at configuration time. External asset references select inputs for the installed procedure.
2. **Launch and collect within the planned scope.** Start from the launch, wait and output-collection paths in `application/application.py` and `application/runtime_helpers.py`. Move procedure-specific logic to benchmark modules. Keep the single exact-match benchmark selector and bind any extra participants, such as cross-tier request drivers and control-plane actions, through explicit planned assignments or already bound software capabilities. Check the retained cross-tier cases when mapping their participants. Use the plan for launch, observation and cleanup of owned resources. Give the procedure the resolved inputs, scoped runtime context and result location.
3. **Finish a self-contained run record.** Adapt the existing JSON manifest and CSV writer to one directory per benchmark invocation with a versioned result manifest, run and procedure IDs, a snapshot of non-secret resolved inputs and their lock identity, pinned and observed asset identities where available, outcome, and relative paths to measurements and logs inside the directory. Keep native outputs such as CSV, NDJSON and trace files. Capture available evidence before releasing resources, including on failures, and finalize the manifest atomically after recording data completeness and any requested teardown result. Preserve the primary failure and distinguish it from cleanup failure. Expose the exact result directory in the CLI output. Update the smoke verifier and selected project readers to use that invocation's manifest.
4. **Prove both input paths and offline use.** Run a retained bundled case and a small digest-pinned external case through the same supported CLI on QEMU. Verify the launched image identity, placement, outcome and required artifacts. Move a result directory and read it offline without the deployment or original checkout. Exercise invalid workload inputs and out-of-scope placement before provisioning. Verify that missing required data and requested teardown failures are recorded separately and cannot pass the run's acceptance check. Use the external case to prove the workload-input boundary.

#### Reuse for measurement and analysis

Start with the existing file writer and use pandas and Matplotlib for study analysis where they fit. DuckDB is an optional offline study tool for querying many result files directly. A rebuildable SQLite index would be a separate future proposal if repeated cross-run lookup warrants a catalog. The run directory remains the record of the run and can be analyzed without a service. For live measurements, first check the runtime's existing sources, including Prometheus when an experiment selects the BR23 Kubernetes observability add-on. A procedure can query its measurement window and export the result before teardown. Evaluate additional collectors on a selected case using its metric semantics, completeness and measurement overhead. [BR23 monitoring scope](rework_kickoff.md#agreed-merge-scope) · [DuckDB file queries](https://duckdb.org/docs/stable/data/multiple_files/overview.html) · [SQLite use cases](https://sqlite.org/whentouse.html) · [Kube-burner time-windowed collection](https://kube-burner.github.io/kube-burner/latest/observability/metrics/)

The first scoped classification procedure records `resources.requested.json`, `resources.runtime.json`, `subscriber.resources.json` and `publisher.<vm-id>.resources.json` as required native artifact roles within result schema v1. Requested allocations retain original numeric inputs, GiB/CPU units and rounding policy. Runtime records retain native crictl/Docker version responses and inspect snapshots. Observations bind to admitted VM identities, the subscriber Job/Pod UIDs and container ID, and publisher container/image identities. The procedure compares admitted Job and Pod requests/limits numerically, then checks containerd's `info.runtimeSpec.linux.resources` CPU quota/period and memory limit and Docker's `HostConfig.Memory` with exactly one active CPU representation (`NanoCpus` or `CpuQuota`/`CpuPeriod`). Missing, conflicting, unlimited or changed policy rejects the workload while retaining partial evidence. Resource checks remain separate from identity checks so policy failure does not prevent cleanup of the exact owned resources. [containerd inspect producer](https://github.com/containerd/containerd/blob/v1.7.24/pkg/cri/server/container_status.go) · [crictl verbose inspection](https://github.com/kubernetes-sigs/cri-tools/blob/v1.27.1/cmd/crictl/container.go) · [Docker inspect resource fields](https://github.com/moby/moby/blob/v27.3.1/api/types/container/hostconfig.go)

These observations establish runtime configuration. Effective Figure 6 quotas require a separate physical gate that binds the running owned process to its container identity and reads its actual cgroup CPU quota/period and memory limit, with stable process/container identities before and after collection. Workload resource usage also needs its own observations. The current procedure uses one worker and two publishers with a bounded readiness timeout and count-based completion protocol. Broader VISION topology and FAST figure cases need further implementation and qualification.

### BR23 workload image release

The approved image-classification fixture is the 60-image licensed flower subset, with twelve lexically first JPEG member names from each of five categories in the TensorFlow `flower_photos.tgz` archive, SHA-256 `4c54ace7911aaffe13a365c34f650e71dd5bf1be0a58b464e5a7183e3e595d9c`. Preserve its CC-BY-2.0 notices and per-image attribution. Track acquisition recipes, source/version identifiers, checksums, selection manifests and notices in Git. Keep JPEGs and model weights in an ignored cache, acquire and verify them through the existing image preparation/build workflow, and embed verified assets and required notices in containers. Offline tests use lightweight fixtures. Rebuild and qualify affected images and clearly label the changed inputs in research outputs. Git history preserves the original ImageNet and MobileNet inputs and their provenance. [Workload guidance](../application/image_classification/README.md) · [Dataset source](https://www.tensorflow.org/tutorials/images/classification)

Normal subscriber preparation verifies and embeds the finite version 1 [model/label notice bundle](../application/image_classification/src/assets/model-labels.NOTICE.txt), bounded to 64 KiB, with lengths and SHA-256 identities in the source manifest and prepared receipt. It preserves the Google/AOSP release statement for a distinct converted MobileNet asset, exact Arm MIT label sidecar with SPDX NOASSERTION, and complete WordNet 3.0 license. The recorded 1000-expression WordNet match and separate TensorFlow ordering provenance establish technical identities without a blanket original-weight grant or a guarantee of underlying training-data rights. The original model and label archives contain no LICENSE or NOTICE member. Publisher flower attribution remains separate. Publication, distribution and fresh image/runtime qualification remain open.

Build each Continuum-owned release image when its workload source and build inputs are final. An existing immutable build can be reused when its provenance matches those inputs. Publish first-party images under `redplanet00` on Docker Hub and record the final repositories and digests in the frozen candidate. Publish finalized images earlier when authorized, or supply the unchanged final references through a verified staging mirror for acceptance. In the staging path, promote the exact tested index and platform manifests to Docker Hub before merge. Verify a clean public pull by digest and the image actually used after local registry staging. Give each released artifact a versioned reference and keep acceptance keyed to its digest. A change to a pinned repository or digest in the candidate follows the candidate replacement rules. [Docker digest semantics](https://docs.docker.com/dhi/explore/security-concepts/digests/) · [Existing translation build receipts](../application/text_translation/PROVENANCE.md)

The normal pilot also accepts an owner-private local export through `source_ref: oci-archive:/canonical/absolute/image.oci.tar@sha256:<runnable-leaf>` with the existing `config_digest` pin. It freezes and fully verifies one archive snapshot, then stages its authenticated leaf in the configured local registry. Local sources support linux/amd64, and external registry sources retain TLS requirements. Local staging requires the applicable operator approval. Publication has its own approval gate.

Ordinary shared QEMU runs use the existing operator-managed registry by setting `provider.config.registry_namespace` and, if needed, `registry_port`. Software image pins determine the common repository prefix for aliases required by installers such as kubeadm. Workload destinations derive from their individual pins. With `registry_refresh: missing`, subsequent runs reuse locally verified content. Continuum forwards the selected controller loopback endpoint to the assigned guests for the run and verifies the pinned image paths through those forwards. The operator manages registry access and lifecycle. Isolated runs can leave the namespace unset and use a free dedicated port. [Configuration reference](configuration_reference.md)

Keep the build source revision distinct from the candidate commit that consumes the digest. Inventory the build context and Dockerfile, upstream base and lock inputs, model and data identities and distribution terms, platform, OCI index and platform manifest/config digests where applicable, registry path, and consuming cases. Verify cold pulls, mirror/cache identity and actual workload image identity from the planned cases. If an image changes, record its new identity and rerun the affected validation on the applicable frozen candidate. Verify repository access and upload authority for the selected namespace before publication. [Current image catalog](../input/configuration/image_requirements.py) · [Current cache verification](../infrastructure/image_registry.py)

The selected classification cold two-store qualification follows the [publisherA ordering](../application/image_classification/README.md#selected-cold-two-store-qualification-ordering) and the kickoff's [corrected execution procedure](rework_kickoff.md#lean-first-slice-sequence). The November 15 A3/B3 comparison has accepted development evidence under this protocol; publication and final frozen-candidate gates remain open. See the [dated outcome](rework_release_handoff.md#cold-comparison-and-packet-continuation--november-15-2026). Use one relevant normal-user preflight for the exact Guest/source/SSH/disks/boot/UID, pinned tools, workspace and resource allocation, then standard builder startup. A successful bespoke P1/readmission/support phase, new Root acceptance chain and repeated whole-guest package/NSS/FD capture are not prebuild requirements. Preserve their historical results without relabeling unfinished reviews. Start a fresh unprimed A store in the approved workspace, or reuse only a verified owned unsolved A; do not require an otherwise unnecessary support-only start/stop/restart. Before the first build, independently observe current rootless user/mount/network isolation, UID/GID maps, slirp loopback isolation, authenticated peer PID/start/executable/socket, storage and exact OCI/native/linux-amd64/sandbox worker policy. The existing fixed builder admission schema and build API stay intact. Its isolation boolean requires these observations, while full qualification, authenticated base resolution and actual per-container RUN/sandbox proofs remain open until observed. Record the daemon PID namespace as observed without claiming an unobserved distinct namespace. Ordinary commands and a short observation record may supply the evidence; add only narrowly necessary missing instrumentation, not another temporary runner or authority framework.

For development, verified local publisher/subscriber exports may feed the first normal slice before cold reproducibility qualification; label recovered cache use and leave cold qualification open. The final cold comparison below remains required and explicitly supersedes prior mandatory base-prefetch ordering. Use fresh unprimed A and B stores for the successful publisherA, subscriberA, publisherB, subscriberB comparison in that order. The first normal publisher build in each store must evidence authenticated resolution of the exact pinned base leaf/config and uncached OCI RUN with owned executor identity/namespace/cgroup observations and successful hashed offline installation and `pip check`. For the cold comparison, subscriberA waits for publisherA's base-resolution, RUN and archive verification, and B receives no A content/cache imports. Missing proof remains unqualified. Do not prewarm through extra pulls, FROM-only solves or cache imports. The November 14 user instruction authorizes diagnosed recoverable retries autonomously, with failed evidence and charges preserved and affected cold comparisons restarted in fresh stores. Preserve all four full controller OCI exports with verified readback, contexts, metadata, logs, notices and proof receipts, including both A exports before exact owned quiescence/cache reclamation. Retain complete graph/digest/attestation/ordered-diff-ID verification, exact same-role A/B runnable leaf/config/ordered-diff-ID comparisons, actual Bookworm ISA/CPU execution and sixty-flower MQTT proofs. Each phase remains bounded to 900 seconds including verification and receipts, within the admitted work/cleanup window for the current operation, preserving prior charges and unknown history. The resumed November 15 continuation authorized a separately bounded 7,200-second comparison (6,900 work plus 300 cleanup); it does not reset or certify the earlier additive window. The full Guest footprint stays within 5 GiB with 2 GiB user-available headroom, including open-unlinked writes, and all existing archive, expansion, cumulative NIC, log, process, CPU and MQTT limits remain applicable. Report sampled footprint/resource observations as sampled checks rather than continuous kernel peaks or quotas. Projection alone establishes no fit proof. Rights, distribution and explicit publication approval remain separate gates.

| Inventory IDs | Current inputs and pre-merge disposition |
| --- | --- |
| `image-{combined,publisher,subscriber}` | `redplanet00/kubeedge-applications:image_classification_{combined,publisher,subscriber}` are mutable references. Use the combined, publisher and subscriber contexts under `application/image_classification/src/` with pinned base/dependencies, the approved licensed flower fixture and acquired MobileNet model/labels as applicable. The paper cases, the DSL example, local processing, Mist and operational image runs reuse this set. Acquire and verify cached assets and preserve required notices, source/version identifiers and per-file checksums. |
| `image-{publisher,function}-knative` | Build a matched HTTP publisher and Knative function wrapper using the approved flower inputs and pinned model. Verify the pair, route and actual digests through Figure 7 and the retained operational case. Historical OpenFaaS source and image identities keep their attribution, with precise retired paths in the exact removal proposal. |
| `empty-columbo`, `empty-kata`, `stress-cpu` | Current references are `redplanet00/kubeedge-applications:empty`, `ansk/empty:empty` and `ansk/empty:stress`. Inspect `application/empty/src` and `application/stress/src` for the Columbo and CPU build inputs. Both Kata build contexts are candidates. The historical helper publishes to `redplanet00`, so recover the exact `ansk/empty:empty` identity or qualify a documented replacement against R04. Verify trace markers for Columbo and Kata. The existing memory workload uses `app.empty`. Share a qualified image only where its workload and markers agree. |
| `translation-{publisher,subscriber}` | Start with the existing `redplanet00/continuum-text-translation-{publisher,subscriber}:en-nl-8aad73b-r1` CPU/amd64 builds. The index and local config pins are already recorded. Verify the platform manifests, locked model and dependencies, and reuse the pair if final inputs match. Otherwise build and publish new digests. [Translation provenance](../application/text_translation/PROVENANCE.md) |
| `tomato-function-knative` and any `tomato-driver` build | The pinned fixture, preprocessing, model, reference outputs and cached function-image export have accepted development evidence. Native inference inside that exact image matches all 32 HTTP samples to their fixed references and passes nine negative cases. This does not establish cold reproducibility, Knative behavior or distribution rights. Build a request-driver image only if the selected workflow needs one; reuse the function artifact where appropriate. Check data, model and code terms separately. [Dated proof and pins](rework_release_handoff.md#cold-comparison-and-packet-continuation--november-15-2026) · [R06 scope](reproduction_inventory.md#additional-nominated-workflows) |
| `wasm-workload`, `wasm-python-baseline` | Historical references are `macko99vu/wasmrust:latest` and `macko99vu/pythonbase:latest`. Recover pinned source and build inputs or qualify documented equivalents. Keep the same workload image across compatible Wasm handlers and the same Python image across Python arms. Record a separate verified artifact when a shim requires different packaging. Pin engine binaries and shims as guest dependencies. [Wasm matrix](reproduction_inventory.md#r12-webassembly-paper) |
| `mpi-array` | Build the array workload from the pinned tutorial Dockerfile and source. The historical `redplanet00/mpi-demo:array` tag serves launcher and workers. Pin the MPI base, and qualify the resulting image with the course operator. Keep the separate historical hello-world image as provenance unless the selected lesson needs it. [MPI source](https://github.com/atlarge-research/continuum/tree/db466d9ee50b771d411d18de17e3dcb720540ffa/application/mpi) |
| `external-proof` and upstream stack dependencies | Use one explicitly pinned external image for the ordinary benchmark contract. Expand the qualified rendered manifests into exact refs for Kubernetes, CNI, metrics, local registry, Jaeger, observability, the selected serverless stack and MPI Operator. Document which control-plane images are mirrors and which are instrumented builds. Track the node binary archive separately from the image pins and qualify both inputs for the affected cases. Pin Kata, KubeEdge, Wasm and Mahimahi guest artifacts as appropriate. Upstream dependencies are pinned in place. [Columbo build and artifacts](columbo_on_continuum.md#br23-instrumented-kubernetes) |

Knative's [fresh module runtime](../modules/software/knative/runtime.py) binds the canonical software selection, controller-only action, complete provider guests, seven staged image roles and three verified upstream YAML members into immutable rendered inputs. The explicit Jammy guest prerequisite, modern Kubernetes 1.35/containerd 2.3.6 cohort and fresh Knative platform have accepted development evidence on their recorded revisions. Platform acceptance includes six ready Deployment/ReplicaSet/Pod and native CRI image/configured-resource chains, provider identity, queue-image preparation and the Kourier Service/EndpointSlice binding. The observed unmatched Envoy HTTP 404 proves listener reachability only. Retained Knative continuation and the optional CRI profile mechanism remain unqualified. Default Focal and stock Kubernetes 1.27 behavior retain their separate scope. [Dated source, pins and limits](rework_release_handoff.md#cold-comparison-and-packet-continuation--november-15-2026)

Reviewed `c432ef9` adds the [normal Knative image benchmark](../modules/benchmarks/knative_image_classification/runtime.py); reviewed `1851b1b` fixes serialization of its resolved inputs into portable results. Its first shape is one worker, one endpoint, fixed one-replica scaling, 150 requests and offered frequency 5 Hz. The matched HTTP exports built from `612b790` have accepted normal CLI functional evidence on `91cffba`: 150 matched invocations, a working endpoint route and successful cleanup. This uses the original warm-interpreter function and does not accept the corrected `305dec5` image lifecycle or wider paper cases. The benchmark verifies the ready Service/Configuration/Revision/Deployment/ReplicaSet/Pod chain, worker placement, function and queue container identities/resources, bounded in-run replica observations and matched request identities. It uses only the admitted controller address for the HTTP destination and the ready Service hostname for the Host header. Endpoint round trips and function-local durations are separate intervals. For paper runs, qualify a function image that constructs and allocates its interpreter per invocation from verified immutable cached assets; include label decoding and interpreter setup in the function interval. Startup file verification and non-inferencing tensor validation remain outside it. The original `612b790` function image reused an interpreter, so its results retain that functional-only protocol attribution. A configured image digest alone does not establish its internal lifecycle. Failures preserve partial native output and independently attempt owned container/namespace cleanup. The bounded extension admits up to eight publishers, one or two workers and minimum one/maximum one to five replicas, with separate endpoint evidence and independently owned cleanup. Required replicas.json distinguishes desired, Ready, pending and terminating Pods; each observed Ready Pod binds its own native function, queue and pause identities on its admitted worker. Fixed-one runs reject Pod/container changes; autoscaling retains exact native ancestry while validating replica changes. Initial/final observations require a Ready Pod, and one CRI read-race refresh shares the original operation deadline. Pending capacity never justifies changing the published worker budget. All containers are prepared before sequential starts under a shared absolute deadline; controller-window group throughput is separate from each endpoint rate. Its native group qualification, variable replicas, multiple workers, the SIGNAL workflow, the retained release case and all frozen-candidate evidence remain open. [Configuration and image-role mapping](configuration_reference.md#br23-knative-development-inputs)

The retained Knative software adapter reconstructs installed image references from the authenticated predecessor's metadata and registry authority, reads its preserved hash-pinned source members and verifies the same provider, native platform chains and configuration. It has no staged-image or registry-forward authority. Guest queries use explicit kubeconfig/CRI endpoints and one absolute 180-second deadline; identity mismatches fail without pulls, apply or repair. Its offline implementation and registration do not establish native retained acceptance. Run that development pilot after the first fresh function slice is accepted; the distinct retained release case remains a later gate.

Retired provider or Mist-only paths and deferred projects stay outside the publication set. The inventory names current source references and target roles. Namespace access, final platform manifests and fresh published digests are checked during execution.

## 7. Phase 4: Artifact Capture, Resume, And Teardown

The shaped software-to-benchmark path authenticates the fresh seed's successful phase receipt, network hash/size and unchanged workspace snapshot before verifying current routes and TC observations under the retained guest identity guard. It never reapplies TC. It requires every policy-bearing observation to match, separating only HTB's nonnegative integer `options.direct_packets_stat` runtime counter and retaining both counter values and all raw observations. This field is printed from the kernel's direct-packet count, which increments during packet enqueue. [iproute2 source](https://kernel.googlesource.com/pub/scm/network/iproute2/iproute2/+/refs/tags/v6.14.0/tc/q_htb.c) · [Linux 5.15 source](https://github.com/torvalds/linux/blob/v5.15/net/sched/sch_htb.c). Equality remains with authenticated prior observations; `effective_tc_comparison: not_performed` preserves the separate formal policy-comparison gate. Requested current netperf uses the existing finite test-owned server leases. Failed checks preserve a new private receipt without overwriting the seed. Current network evidence must remain present and unchanged before phase completion and must appear in the portable bundle. This implementation does not establish native retained acceptance or continuous network equivalence.

This is a cross-cutting runtime concern rather than a separately requested `run.targets` phase, but it is part of the pipeline.

### Owned behaviors

1. experiment lock writing during bootstrap before infrastructure or resume execution,
2. schema-v2 state persistence after each executable phase,
3. explicit resume validation by state schema, phase ordering, resume-contract hash, and an authenticated SSH marker from every recorded managed guest when skipping infrastructure,
4. final SSH access hints,
5. optional provider teardown when `delete_on_exit` is enabled, while retaining `state.json` as a last-known deployment snapshot and post-mortem artifact.

### Primary code surfaces

1. `input/configuration/experiment_lock_writer.py`
2. `infrastructure/state.py`
3. `continuum.py`
4. provider `delete_vms(...)` implementations
5. `scripts/test/run_tests.py` and `scripts/test/support/e2e_utils.py` for operational evidence checks

### Operational success evidence

1. the lock and persistent `state.json` are present and have matching `resume_contract` hashes,
2. resume is requested only by `run.targets` that omit infrastructure and rejects legacy, malformed, incompatible, or currently unreachable state cleanly,
3. final artifact/log locations are discoverable,
4. SSH preflight failure preserves `state.json` and occurs before Ansible, software, application, or new phase-state saves,
5. QEMU E2E success classification first binds `state.json` to the current run by requiring its timezone-aware save timestamp not to predate the freshly written experiment lock, then checks that teardown leaves no expected owner-scoped domains behind,
6. benchmark smoke reports a stable `teardown_failure` when retained QEMU domains remain after a delete-on-exit application leg.

The presence of `state.json` does not assert that infrastructure currently exists. It remains available after successful or failed teardown. A later explicit resume is currently supported only for QEMU, and may proceed only when all recorded guests are reachable. AWS, GCP, and bare-metal resume paths fail closed until their retained-provider lifecycle is supported and verified. Bare-metal remains release-unsupported independently of resume handling. The SSH marker proves authenticated command execution but does not provide stronger guest identity attestation.

## 8. Mapping To `run.targets`

`run.targets` is a request surface, not the full internal pipeline.

Current mapping:

1. `infrastructure` -> phases 0, 1, and 4
2. `software` -> phases 0, 1 or QEMU resume-from-1, 2, and 4
3. `application` -> phases 0, 1 or QEMU resume-from-1, 2 or QEMU resume-from-2, 3, and 4

Current runtime note:

1. `application` is parsed, planned, and executable,
2. benchmark smoke/teardown has a concrete runner evidence path,
3. Phase-E resume integrity uses the same contract in the lock and state artifacts.

## 9. Operational Testing Implications

The runtime pipeline should be tested at phase boundaries, not just by final pass/fail output.

Minimum assertions per phase:

1. Phase 0: parser succeeds or fails with the expected invariant error.
2. Phase 1: state file, SSH/IP materialization, and optional network artifacts exist and pass the structured netperf verifier when network validation is enabled.
3. Phase 2: centralized software plan executes and state advances to `software`.
4. Phase 3: benchmark artifacts and metrics are emitted, with runner-visible functional markers, stdout metric-table evidence, and structured metric-artifact sanity checks on the resumed K8s benchmark smoke path.
5. Phase 4: lock/state resume contracts match, explicit resume passes all-guest reachability, and teardown classification behaves consistently.

Use `docs/operational_testing_strategy.md` for the test strategy that sits on top of this phase model.

Current lightweight smoke baseline:

1. infrastructure-only: `configs/experiments/smoke/infra_one_vm.yaml`
2. infrastructure plus software: `configs/experiments/smoke/software_k8s_two_vm.yaml`
3. network validation: `configs/experiments/smoke/network_netperf_two_vm.yaml`
4. benchmark smoke:
   - `configs/experiments/benchmark_smoke/01_infra_k8s_three_vm.yaml`
   - `configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml`
   - `configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml`

Preferred operational shape for the Kubernetes path:

1. bootstrap and planning on the benchmark-capable smoke config,
2. infrastructure deployment and verification,
3. resume into software deployment and verification on the same VMs,
4. resume into benchmark execution on the same VMs,
5. teardown only after the final phase, while retaining logs, lockfiles, and the last-known state snapshot.
