# YAML Configuration Reference

Factual support is tracked in `docs/release_certification_matrix.md`. The [rework plan](rework_kickoff.md) sets release scope and `docs/rework_milestone_release_plan.md` sets release rules. Shipped inventory covers every tracked `.yaml` under `configs/experiments/` and `configs/profiles/`, including explicitly classified templates. Legacy `.cfg` inputs and test fixtures are separate inventories.

Resume requires the same revision, base path, topology and software contract, QEMU only, in linear infrastructure → software → application order. Cross-commit resume, arbitrary software replacement and concurrent shared-base-path runs are unsupported. Run only one active Continuum invocation per Unix account on each physical host, even across base paths. A fresh QEMU infrastructure run stops verified old Continuum guests of that account on the controller and scheduled workers. Sequential same-application changed-parameter sweeps remain candidate-only until cleanup/idempotence is demonstrated.

The accepted registry setting is `run.registry_refresh: missing|all`, default `missing`. The removed `run.image_prefetch` key and off/on values have no aliases; old-format locks must be regenerated from current source inputs, not replayed.

This is the user-facing reference for Continuum's YAML input model.

Continuum uses three YAML document kinds:

1. `ContinuumExperiment`: the runnable experiment file
2. `ContinuumEnvironment`: the provider/environment profile
3. `ContinuumSoftware`: the software/orchestrator profile

The active examples live under `configs/experiments/`.

Ordinary `python3 continuum.py <experiment>.yaml --output-dir /absolute/private/results` uses the canonical coordinator. `CONTINUUM_PILOT_ADMISSION` is retired. Configure a dedicated existing owned `provider.config.base_path` and the allocated `ip.prefix`, `ip.middle` and `ip.middle_base`, with existing topology, placement and owner transports. Optional `bridge` and `gateway` select the physical attachment; defaults are `virbr0` and the configured workload subnet's first address. Actual bridge/subnet/route and conflict checks remain mandatory. Reserved addresses are derived deterministically, including base slots for fresh producers and only workload slots for retained consumers. UID, machine identity, libvirt service UID and resolved owner roots are observed and rechecked under account guards. No duplicate host map is required.

The closed `provider.config.tools` mapping accepts absolute local `guest_python_bundle`, `guest_python_manifest`, `regctl` and `flannel_manifest` locators. Supply the first pair for managed guest Python, regctl when the planned workflow consumes images, and the Flannel source for selected Kubernetes-based software. Existing fixed content/member checks apply; unused tools are not opened. The runtime records the venv invocation path separately from resolved executable identity/hash and keeps an eight-GiB cold declared-blob limit. Output defaults to the workspace's sibling `<workspace-name>-results`, must be owner-private and separate from the workspace, and contains exclusive per-run directories. Fresh workspaces must be empty. Cache-only reuse and locator-sensitive fingerprints remain CUT parity work. Existing profile examples require operator-owned dedicated paths and consumed acquired inputs before execution.

Set QEMU `provider.config.registry_namespace` to a reserved path such as `continuum/course` for the operator-managed registry. The controller connects through `127.0.0.1` using `provider.config.registry_port`, an integer from 1024 through 65535 with implicit default 5000. The operator must approve access and image staging under that namespace. Runs share verified pinned images, and guest SSH forwards close at the end of the run. The repository prefix organizes writes, and the forwards expose the registry API to assigned guests. Use this mode with a trusted service and guests under the operator's access policy. A change to the namespace or port prevents resume. Profiles without a namespace use the isolated registry path, which requires a free loopback port.

This reference documents the schema and module identifiers accepted by the rework parser. It is not a release-support matrix. Runtime support claims are limited to the rows marked `certified` in `docs/release_certification_matrix.md`.

## BR23 Knative development inputs

The canonical BR23 pilot uses `run.targets: [infrastructure, software, benchmark]` and one `benchmark` mapping with `id`, `type`, `assign_to` and `config`. The older `application` phase and `pipeline` examples elsewhere below describe the pre-cut path awaiting coordinated retirement. Knative Serving is the active serverless backend. The dated OpenFaaS evidence and Git history preserve the original inputs. The [current configuration contract](configuration_restructuring_design.md#71-br23-configuration-and-module-cutover) owns the coordinated cutover.

Select software type `knative` with explicit `config.image_pins` for `activator`, `autoscaler`, `controller`, `webhook`, `queue-proxy`, `kourier-controller` and `envoy`. Each pin supplies an immutable `source_ref` and `config_digest` for Linux/AMD64. Its assignment must equal the complete assignment of its bound Kubernetes provider, with one cloud controller and workers. The current runtime requires Kubernetes `v1.35.0`, pinned containerd 2.3.6 and the explicit QEMU `guest_release: "22.04"` cohort. Installation is fresh and controller-scoped. A retained software verifier is registered for development qualification: it binds predecessor source/image/guest identities and only reads existing state, under one 180-second query budget, without pulls, installation or repairs. Native retained-continuation acceptance remains open. The [development evidence](rework_release_handoff.md#cold-comparison-and-packet-continuation--november-15-2026) distinguishes accepted platform behavior from function and release qualification.

Select benchmark type `knative_image_classification`, assigned to that complete Knative provider, with a separately selected `endpoint_runtime` covering endpoint participants. The development runtime admits exactly one controller, one or two workers, one to eight endpoints, `min_scale: 1` and `max_scale` from one to five. Both scale defaults are one. Defaults are `count: 150`, `frequency_hz: 5`, `timeout_seconds: 300` and `threads: 1`; all are finite and validated before runtime effects. Supply `application_worker_cpu`, `application_worker_memory`, `application_endpoint_cpu` and `application_endpoint_memory` explicitly: CPU is cores and memory is GiB. Functions run only on the assigned workers, while each queue proxy has separately recorded resource requests and limits. The Service explicitly uses Knative Pod Autoscaler, concurrency metric/target one and container concurrency one. Broader topology and native scaling qualification remain open.

Benchmark `image_pins` has exactly `function` and `publisher` roles. Prepare/build these with the existing classification image helper's `function` and `http_publisher` roles respectively; its `http_publisher` export becomes the benchmark's `publisher` pin. An unpublished local export may use `source_ref: oci-archive:/absolute/private/path/image.oci.tar@sha256:<leaf>` plus its verified `config_digest`. The archive parent must be owned by the invoking user with mode `0700`. Images remain outside Git and publication requires separate approval. Portable results label `backend: knative` and the fixed `asset_manifest_sha256`, preserve endpoint round trips and function-local durations, and count only matched invocation and fixture identities. No cross-host clock subtraction or kernel resource-enforcement claim follows from these measurements. Every endpoint prepares its container before the controller issues sequential starts. One absolute group deadline includes start and observation RPCs. Results require every planned endpoint, retain `publishers.json` and per-endpoint raw artifacts, and report each publisher rate separately from `controller_group_achieved_rate_hz`, measured over the controller interval from before the first start through last observed completion. Sequential starts do not establish simultaneous offered load. Endpoint-group native qualification remains open.

Select `knative_signal_classification` for the frozen tomato-signal pilot with the same complete provider and endpoint bindings and four explicit application resource allocations. Its initial shape is one worker, one endpoint and `min_scale: 1`/`max_scale: 1`; defaults are 32 requests, offered 5 Hz and a 300-second group deadline. `threads` is rejected because the signal function preserves its baked persistent CPU command. Its two image pins use the SIGNAL helper's `function` and `publisher` outputs, including unpublished owner-private `oci-archive:` inputs. The [signal workflow](../projects/edgeless-signal/README.md#normal-knative-pilot) records preparation and fixed reference identities. Before effects the adapter verifies the tracked textual reference's SHA-256, and the portable bundle requires those exact bytes as `references.json`. Resolved inputs retain `input_set`, `reference_sha256`, `model_sha256` and `recipe_sha256`; independently extracted `reference_agreement` and `invocation_dataset_label_accuracy` have separate meanings. Native SIGNAL Knative acceptance remains open.

The Knative recipe configures the deterministic domain suffix `continuum.test` for externally exposed routes. The endpoint connects to the admitted controller IPv4 address on NodePort 31080 and sends the ready Service hostname as its Host header, without resolving that hostname through DNS. Cluster-local `svc.cluster.local` URLs are rejected. Before any measured invocation, a bounded endpoint request to `/healthz` must return HTTP 200 and the function's ready body; each endpoint response is preserved as `publisher-<vm_id>.route.http` and receives no completed-invocation credit.

Required `replicas.json` preserves sampled desired, active, Ready, pending and terminating counts, Pod/container identities and per-Pod native query bindings. Every listed Pod must match its exact ReplicaSet owner, immutable images, resources and admitted worker affinity, including pending and terminating Pods. Initial/final acceptance requires a Ready replica; pending capacity is recorded during autoscaling. Each observed Ready Pod is verified through actual CRI function/queue containers, images and pause sandbox on its assigned worker. Fixed-one runs reject Pod/container replacement; autoscaling allows validated replica changes under unchanged native ancestry. A disappearing CRI read permits at most one fresh snapshot/rebind within the same absolute deadline; identity/resource mismatches remain fatal. These are sampled configuration observations, without continuous-health or kernel-enforcement claims. Keep published worker budgets explicit; unschedulable replicas do not justify silently increasing memory.

### Seven-VM retained Knative release case

The distinct `ops-serverless-retained-knative` case uses [the software seed](../configs/experiments/ops-serverless-retained-knative-seed.yaml), [the benchmark continuation](../configs/experiments/ops-serverless-retained-knative.yaml) and [the pinned Kubernetes/Serving profile](../configs/profiles/software/k8s-knative135.yaml). These are operator-copy templates, not a release or launch grant. They preserve the [historical seven-VM shape](release_evidence_qemu_openfaas_image_2026-07-08.md): three cloud VMs with six vCPUs/4 GiB/quota 1 each, four endpoint VMs with two vCPUs/2 GiB/quota 0.5 each, 26 vCPUs/20 GiB total, with no emulation or netperf. The active backend and licensed flower fixture differ from historical OpenFaaS inputs; the old evidence and input identities remain historical. Live execution follows node4 maintenance and qualification on Ubuntu 22.04, the final exact source and its required acceptance passes, and the fresh workflows sharing both host accounts. [Release order](rework_milestone_release_plan.md#5-exact-candidate-acceptance) · [Case contract](reproduction_inventory.md#knative-serverless-qualification-for-br23)

Create the private environment profile `~/.continuum/configs/profiles/environment/ops-serverless-retained-env.yaml` by copying the existing QEMU environment structure. Set `guest_release: '22.04'`, `cpu_pin: true`, `delete_on_exit: false` and `netperf: false`; provide a dedicated existing workspace, the actual bridge/gateway, coordinator-assigned workload/base addresses, and valid consumed `tools` locators for the qualified guest Python bundle/manifest, regctl and the exact Flannel manifest. Set `external_physical_machines` to the actual same-login node3 worker entry. The complete `placement` mapping must assign VM IDs `"1"`–`"4"` to `local` (node4) and `"5"`–`"7"` to that exact worker entry: controller and two workers plus the first endpoint stay local, and three endpoints run on node3. Keep actual addresses, logins and tool paths in this private profile. Use the same configured absolute workspace spelling on both owners, with actual roots and identities checked separately by the ordinary workflow. Admit at least twenty local and six remote representative cores for pinning; synthetic planning is not capacity admission. [Owner and pinning checks](smoke_runner_isolation.md#canonical-multi-host-admission)

Copy both experiment templates into the same private input directory. In the consumer only, replace the two `/REPLACE_WITH_PRIVATE_INPUT/` OCI archive locators with actual owner-private inputs, preserving their exact leaf/config pins: the corrected per-invocation `305dec5` function and unchanged `612b790` publisher. Do not substitute a registry name for an unpublished image. Keep both archive parents owned and `0700`, verify the actual archives through normal acquisition, and use the supplied software profile's immutable Kubernetes `v1.35.0`, Serving/Kourier `1.24.0` and exact Flannel image/manifest inputs. Do not alter topology, placement, software or paths between the two calls. The seed selects infrastructure/software and omits a benchmark mapping as required by the resolver; benchmark-only selection derives the software predecessor requirement. Both legs retain the deployment and must have the same resolved resume fingerprint and reviewed source. Preserve both locks and the successful producer receipt; the consumer authenticates them through the existing predecessor and retained-software checks, including Knative's read-only verifier.

After release and fresh guarded admission, invoke the ordinary CLI twice from that same source with the qualified launcher, first `<qualified-python> continuum.py <private-input>/ops-serverless-retained-knative-seed.yaml --output-dir <private-results>`, then `<qualified-python> continuum.py <private-input>/ops-serverless-retained-knative.yaml --output-dir <same-private-results>`. The consumer requires all three Kubernetes nodes Ready, a route from all four endpoints and 150 matched outcomes each (600 total). It preserves offered 5 Hz per endpoint, one in-flight request/thread and 1-CPU/1-GiB application budgets. `min_scale: 1` and `max_scale: 1` deliberately select the accepted fixed-one identity protocol; the 900-second group deadline bounds completion, not attainment of a 30-second or aggregate 20-Hz load. Record actual achieved endpoint and enclosing group rates separately. Normal workload cleanup removes invocation-owned publishers and the Service namespace while all seven VMs remain retained. Verify actual retained UUID, owner, disk, boot and SSH bindings, current placement and unrelated before/after inventories on both hosts; preserve the normal result and deployment-retention receipts. This preparation supplies no new native, sustained-rate, scientific, final-candidate or release acceptance, and authorizes no removal or automatic teardown of the retained guests.

Required `kernel_resources.json` records point observations for the function, queue and endpoint publisher. The Jammy Knative runtime binds each running process to its native container, PID/start time and cgroup, checks a complete guest cgroup-v2 hierarchy view, compares actual CPU/memory limits with the allocation and records ancestor caps and usage counters. Memory comparison uses the observed guest page size and retains requested bytes alongside the kernel-rounded limit. Validation and transport errors remain fatal; only identified process disappearance permits bounded read-race handling or an explicitly unobserved short publisher. An already exited publisher receives no kernel-policy pass. Complete samples do not establish exclusive capacity under shared ancestors, physical-host caps, continuous usage or peaks. Native kernel qualification remains open until reviewed physical evidence is supplied.

The shared endpoint recipe selects Mosquitto `2.0.11-1ubuntu1.2` for Ubuntu 22.04 guests, matching the [Ubuntu AMD64 package](https://packages.ubuntu.com/jammy/mosquitto), and preserves `1.6.9-1` for the default Focal cohort. Explicit role overrides remain possible. After refreshing package metadata, installation checks the exact selected version before retrying a package fetch. Retained endpoint verification derives its expected package from the authenticated prior guest-release configuration; it never upgrades or repairs the guest during verification.

## BR23 KubeEdge development inputs

The fresh canonical `kubeedge` software adapter selects exactly one cloud controller and one through ten edge workers through one software assignment, typically `assign_to.any_of` with cloud and edge clauses. Use `run.targets: [infrastructure, software]`, QEMU with explicit `guest_release: "22.04"`, and `config.kube_version: v1.27.0` with the seven explicit stock Kubernetes `image_pins`. The selected KubeEdge version is `v1.22.0`; its verified installer, four immutable Linux/AMD64 image/config pairs and the existing two pinned Flannel inputs form one finite cohort. The exact two-VM Jammy software pilot at `c916926` has independent development acceptance; this does not qualify other topologies or workloads.

The module owns scoped registry and cluster actions, preserves the edge-host Mosquitto chart broker with its pinned `1.6.15` image, and keeps the ordinary kubelet stopped on edgecore guests. Private bootstrap token copies are retired on success or failure. Native queries retain exact Ready node identities and addresses, the distinct Kubernetes and edgecore versions, admitted provider Pod ownership/placement/images, CRI containers and pause sandboxes. Edgecore advertises `v1.31.12-kubeedge-v1.22.0` from its pinned implementation; that differs from the selected controller's `v1.27.0`. The classification adapter admits a fresh workflow with exactly one cloud controller, one edge worker and one endpoint on explicit Jammy guests. Assign `kubeedge` to cloud/edge, `endpoint_runtime` to the endpoint and benchmark `image_classification` to the edge worker; use all three run targets and the existing pinned publisher/subscriber inputs. The subscriber image targets the edge worker and the publisher targets the endpoint. Mixed tiers, extra edges/endpoints and retained execution fail before effects. The exact `407f2cf` pilot has independent count-based workload, software, network, point-resource and cleanup development acceptance. Printed prediction signatures match the reference at six decimal places, but direct input/request-to-prediction pairing remains unproven. Grouped, retained, scientific and frozen-candidate qualification remain open. The [current plan](rework_kickoff.md) records the accepted scope and next steps.

Verified Node-owned file-backed static Pods bind native container and pause UIDs through matching `config.mirror`/`config.hash` annotations; ordinary controller-owned Pods retain their API UIDs. Fixed non-sidecar init components require API Completed/exit-zero records, consistent container IDs, exact admitted immutable image IDs and native image leaf/config verification on their assigned guests. Their past processes need not remain inspectable in CRI and receive no native-process observation claim. Running containers and pause sandboxes retain strict native identity checks; query failures remain fatal.

## BR23 replay trace declarations

Use fresh QEMU guests with at least one endpoint and at least one cloud or edge guest. Enable `infrastructure.network.emulation` and set `provider.config.delete_on_exit: true` in the environment. Leave endpoint pairs and retained phases unset. Replay shapes traffic in both directions between each endpoint and the selected cloud and edge guests. Management SSH and outbound traffic to other destinations use their ordinary routes. All five fixed presets and a supplied pair have development runs covering cloud and edge peers and an SSH bypass observation. Frozen-candidate qualification remains due. [Development evidence](rework_release_handoff.md#ordinary-cli-development-checks--november-23-2026)

Fixed presets are `4g_us_verizon_mahimahi`, `lte_nl_kpn_mahimahi`, `5g_nl_kpn_mahimahi`, `5g_obstacled_nl_kpn_mahimahi` and `evdo_us_verizon_mahimahi`. Each selects the installed guest paths and SHA-256 pins for its two traces from the pinned Mahimahi source. The lock records both directions. An explicit pair for a fixed preset must match its paths and checksums exactly.

To supply your own traces, use `custom_mahimahi` and put the following fragment in the experiment alongside its existing `infrastructure.clusters` settings. Use regular files with nondecreasing integer packet-opportunity timestamps. Run `sha256sum traces/uplink.trace traces/downlink.trace` from the experiment directory and substitute each lowercase digest for the example value. The paths refer to coordinator files, resolved relative to the experiment or given as absolute paths. Execution verifies the bytes and timestamps locally and verifies the staged copies in the guest.

```yaml
infrastructure:
  network:
    emulation: true
    wireless_preset: custom_mahimahi
    trace_pair:
      uplink:
        path: traces/uplink.trace
        sha256: sha256:0000000000000000000000000000000000000000000000000000000000000000
      downlink:
        path: traces/downlink.trace
        sha256: sha256:1111111111111111111111111111111111111111111111111111111111111111
```

Configuration and offline lock replay validate declarations without opening coordinator files. Trace declarations on ordinary presets, incomplete pairs, unknown fields and malformed digests are rejected. Ordinary 4g/5g locks omit the trace field.

## File Model

Canonical software-to-benchmark continuation can verify an already shaped QEMU deployment. Keep the same source, runtime root, topology, software, network and image contract. Preparation derives guest and base reservations for a fresh seed and workload-only reservations for retained consumers from the unchanged configured allocation. Before any resumed phase effects, the coordinator authenticates the successful seed's network snapshot by hash and size against its unchanged workspace copy, then verifies current routes and TC observations without applying or repairing policy. Requested netperf uses fresh explicitly owned leases and cleanup. The new `retained_network_validation.json` and the authenticated predecessor snapshot are required portable evidence. Infrastructure-to-software shaping remains unsupported. Native shaped continuation qualification remains open.

Kubernetes verifies only its `kube-system` and `kube-flannel` Pods and CRI sandboxes; missing, unexpected or misconfigured resources inside those namespaces still fail. Knative separately verifies its own platform namespaces. After read-only retained-software verification, benchmark staging and forwarding use the complete already declared software-plus-benchmark image set, with target guests and SSH proofs derived from that same set. This supplies actual staged provider image bindings, including queue-proxy and pause, just as a fresh full run does. It does not rerun software installation, pull images during provider verification or manufacture staging evidence from predecessor metadata. The owned local registry and finite blob-budget checks apply to the complete staged set.

An experiment references one environment profile and one software profile:

```yaml
schema_version: 1
kind: ContinuumExperiment

use:
  environment: local-qemu
  software: k8s-endpoint-runtime
```

Profile references resolve in this order:

1. relative to the experiment file,
2. relative to the repository root,
3. `configs/profiles/<kind>/`,
4. `~/.continuum/configs/profiles/<kind>/`.

## Experiment Schema

Top-level keys for `ContinuumExperiment`:

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `schema_version` | integer | yes | Must be `1` |
| `kind` | string | yes | Must be `ContinuumExperiment` |
| `use` | mapping | yes | Profile references |
| `run` | mapping | yes | Phase selection and runtime flags |
| `infrastructure` | mapping | yes | Cluster topology and network |
| `benchmark` | mapping | only when `run.targets` includes `application` | Must be omitted otherwise |

### `use`

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `environment` | string | yes | Environment profile reference |
| `software` | string | yes | Software profile reference |

### `run`

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `targets` | list of strings | yes | none | Non-empty, no duplicates |
| `registry_refresh` | string | no | `missing` | Allowed: `missing`, `all`; refresh missing/invalid required registry images or all required images |
| `prepare_for_resume` | boolean | no | `false` | Only valid with `targets: [infrastructure]`; prepares retained infra for later resume |

Use the environment profile's `delete_on_exit` setting to request VM teardown after a run.

Allowed `run.targets` values:

- `infrastructure`
- `software`
- `application`

`application` enables phase-3 benchmark/application execution and requires a `benchmark.pipeline` definition.

State reuse is explicit. Omitting `infrastructure` from `run.targets` requests a resume from the last-known snapshot at `<base_path>/.continuum/state.json`; merely finding that file never triggers resume. Before software or application work begins, every managed guest recorded in the snapshot must pass the authenticated SSH reachability preflight. Recorded guest names and IPs must be globally unique, and each category's names, IPs, and recorded/configured counts must agree.

Infrastructure-skipping resume is currently supported only for QEMU. AWS and GCP resume requests are rejected; run the infrastructure phase in the same execution for those cloud providers. Bare-metal resume is also rejected, and the provider remains release-unsupported. It can be enabled separately after its provider validation is repaired and a supported YAML profile plus host-backed evidence are available.

`state.json` is retained after completed runs, including runs with `delete_on_exit: true`. It is a last-known deployment snapshot and post-mortem artifact, not evidence that the recorded resources still exist or are currently reachable.

`prepare_for_resume: true` keeps selected later-phase software prerequisites available during an infrastructure-only retained run. Use it only for retained-resume workflows such as the benchmark smoke infrastructure leg; generic infrastructure-only runs should leave it omitted or `false`.

`registry_refresh: missing` preserves valid cached required registry images; `registry_refresh: all` refreshes every required image. Cache priming and guest preload are separate operations, not alternate meanings of this setting.

## Infrastructure Schema

Top-level `infrastructure` keys:

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `clusters` | list | yes | Non-empty |
| `network` | mapping | no | Defaults are materialized by parser |

### `infrastructure.clusters[]`

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `id` | string | yes | Unique across clusters |
| `tier` | string | yes | `cloud`, `edge`, or `endpoint` |
| `resources` | mapping | yes | Currently only `vms` |

### `infrastructure.clusters[].resources.vms`

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `count` | integer | yes | none | `>= 0` |
| `spec` | mapping | no | parser fills defaults | VM resource specification |

### `infrastructure.clusters[].resources.vms.spec`

| Key | Type | Required | Default when `count > 0` | Notes |
| --- | --- | --- | --- | --- |
| `cores` | integer | no | `1` | Must be `>= 1` when `count > 0` |
| `memory_gb` | number | no | `1.0` | Must be a finite number `>= 0` |
| `cpu_quota` | number | no | `1.0` | Must be `>= 0` |
| `storage_read_mbps` | number | no | `0.0` | Must be `>= 0` |
| `storage_write_mbps` | number | no | `0.0` | Must be `>= 0` |

QEMU/libvirt represents VM memory at whole-KiB precision. A positive request that is not already KiB-aligned is rounded upward by less than one KiB at the QEMU generation boundary; the canonical and normalized `memory_gb` values remain unchanged. AWS and GCP VM memory is determined by the configured provider machine type.

### `infrastructure.network`

| Key | Type | Required | Default | Notes |
| --- | --- | --- | --- | --- |
| `emulation` | boolean | no | `false` | Enable network emulation |
| `wireless_preset` | string | no | `4g` | Non-empty string |
| `overrides` | mapping | no | `{}` | Only supported override keys allowed |

Supported network override keys:

- Numeric: `cloud_latency_avg`, `cloud_latency_var`, `cloud_throughput`, `edge_latency_avg`, `edge_latency_var`, `edge_throughput`, `cloud_edge_latency_avg`, `cloud_edge_latency_var`, `cloud_edge_throughput`, `cloud_endpoint_latency_avg`, `cloud_endpoint_latency_var`, `cloud_endpoint_throughput`, `edge_endpoint_latency_avg`, `edge_endpoint_latency_var`, `edge_endpoint_throughput`
- String: `cloud_location`, `edge_location`

The canonical QEMU path preserves route, traffic-control and requested Netperf observations in its existing network-validation receipt. Shaped links compare the complete selected HTB class, netem and IPv4 destination-rule sets against the rendered plan. Exact kernel bandwidth and delay values come from bounded read-only rtnetlink queries, with the admitted iproute2 5.5/5.15 timing conversion and guest `/proc/net/psched` recorded; for example, a requested 7.5-ms legacy delay becomes 7,499,968 kernel nanoseconds. `passed_selected_policy_fields` verifies these observed fields, not continuous enforcement or achieved throughput. Distribution-table identity remains unobserved; the command requesting the normal distribution and its execution are retained separately. HTB burst/quantum and direct-queue defaults are recorded as native observations rather than explicit configured allocations. Retained deployments additionally compare current route and TC observations with their authenticated predecessor, excluding only the validated HTB direct-packet counter. Failures preserve partial observations and never trigger policy repair.

## Environment Profile Schema

`ContinuumEnvironment` currently defines `provider`.

Top-level keys:

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `schema_version` | integer | yes | Must be `1` |
| `kind` | string | yes | Must be `ContinuumEnvironment` |
| `provider` | mapping | yes | Provider selection and config |

### `provider`

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `name` | string | yes | Non-empty provider name |
| `config` | mapping | no | Defaults filled by parser |

### `provider.config`

| Key | Type | Required | Default |
| --- | --- | --- | --- |
| `base_path` | string | no | `$HOME` |
| `cpu_pin` | boolean | no | `false` |
| `external_physical_machines` | list of strings | no | `[]` |
| `placement` | mapping, QEMU only | no | Absent: existing automatic placement |
| `ip` | mapping | no | `{prefix: "192.168", middle: 100, middle_base: 90}` |
| `netperf` | boolean | no | `false` |
| `delete_on_exit` | boolean | no | `false` |

QEMU's optional `placement` maps canonical positive VM-ID strings to exact configured owners, for example `{"1": "local", "2": "matthijs@node3"}` when the external machine list contains `matthijs@node3`. A supplied map must cover every VM exactly; unknown owners, missing or extra IDs and noncanonical keys are errors. The map selects the host, preserves VM identity and participates in lock replay and resume compatibility. Explicit pinned placement consumes only the selected owner's admitted CPU IDs; unpinned placement does not imply exclusive CPU capacity. The canonical runtime requires exact per-owner physical admissions and held account guards before multi-owner provisioning; a placement map alone grants no host authority. With `cpu_pin: true`, the normal path renders the admitted per-owner pins and requires native effective singleton vCPU-affinity masks before phase effects and at final verification, including retained admission. Raw point observations and failures remain in `<base_path>/.continuum/cpu_affinity.jsonl` for collection with the existing case evidence. Base guests remain unpinned. This proves neither continuous affinity nor exclusive host CPU use, and live pinning qualification remains open until an appropriate normal workflow passes.

### `provider.config.ip`

| Key | Type | Required | Default |
| --- | --- | --- | --- |
| `prefix` | string | no | `"192.168"` |
| `middle` | integer | no | `100` |
| `middle_base` | integer | no | `90` |

## Software Profile Schema

Top-level keys for `ContinuumSoftware`:

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `schema_version` | integer | yes | Must be `1` |
| `kind` | string | yes | Must be `ContinuumSoftware` |
| `software` | mapping | yes | Contains `modules` |

### `software.modules[]`

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `id` | string | yes | Unique module instance id |
| `type` | string | yes | Accepted module type |
| `assign_to` | mapping | yes | Exhaustive resource authorization envelope |
| `config` | mapping | yes | Module-local config |

Software `assign_to` accepts exactly one of `match` or `any_of`. `match` is one exact-match clause with implicit AND across its key/value predicates:

```yaml
assign_to:
  match:
    cluster: cloud-1
```

`any_of` is the set union of exact-match AND clauses:

```yaml
assign_to:
  any_of:
    - cluster: cloud-1
    - cluster: edge-1
```

The resolved resources are the module's exhaustive authorization envelope. Module roles, capabilities, and topology rules may partition or validate resources inside that envelope, but must never implicitly add resources outside it. `any_of` is software-only; benchmark-stage selectors remain match-only.

The module-owned `observability` runtime accepts `config: {}` and requires the whole assignment of exactly one bound `capability.observability_host` provider. The assigned cloud nodes comprise one controller and at least one worker. Its playbook runs on that controller. Image obligations and hostname affinity cover the assigned workers and the controller's node-exporter. The initial port uses kube-prometheus source commit `1155c2e69edc68938e6a6ad7a89355c7ddbba551`, its verified source-member inventory and eleven immutable Linux/AMD64 image/config pairs. Before application, the role requires the running Kubernetes server to report version 1.27. Source preparation verifies a size-limited HTTPS download in private temporary inputs, preserves setup CRD bytes and rewrites the eight known workload manifests. Before the first apply, the role requires absence of the monitoring namespace, every cluster-scoped and outside-monitoring write target, and the operator's kubelet Service/Endpoints.

Observability source, decoded controller responses, normalized verification and partial-failure receipts are retained under the invocation's private `software/module-<index>/` evidence directory. The module preserves the existing Grafana/Prometheus readiness and owned forwarding checks. Qualification of the exact retained 4g case, current guest services, SSH access hints and fresh image pulls remains open. Those gates require admitted CLI, network and physical execution. Legacy role callers use their existing checkout branch until the approved cutover. [Retained scope and monitoring acceptance](rework_kickoff.md#agreed-merge-scope)

Accepted module types:

- Executable orchestrators: `none`, `kubernetes`, `kubeedge`, `kubecontrol`, `kube_kata`. Historical schema inspection recognizes `mist`, but runtime dispatch rejects that standalone edge-tier selector; use explicit paired endpoint groups with `endpoint_runtime`.
- Addons: `endpoint_runtime`, `observability`

Current module config keys:

| Module Type | Keys |
| --- | --- |
| `none` | none |
| `kubernetes` | `cache_worker`, `kube_version`, `kube_deployment` |
| `kubeedge` | `cache_worker`, `kube_version` |
| `kubecontrol` | `cache_worker`, `kube_version`, `kube_deployment` |
| `kube_kata` | `cache_worker`, `kube_version`, `kube_deployment`, `runtime`, `runtime_filesystem` |
| `mist` | Retired standalone edge-tier execution; historical schema recognition only |
| `endpoint_runtime` | none |
| `observability` | none |

Current enumerated module values:

- `kube_version`
  - `kubernetes`, `kubeedge`: `v1.27.0`
  - `kubecontrol`, `kube_kata`: `v1.27.0`, `v1.26.0`, `v1.25.0`, `v1.24.0`, `v1.23.0`
- `kube_deployment`: `pod`, `container`, `file`, `call`
- `runtime`: `runc`, `kata-qemu`, `kata-fc`
- `runtime_filesystem`: `overlayfs`, `devmapper`

## Benchmark Schema

`benchmark` is only valid when `run.targets` includes `application`.

Top-level keys:

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `pipeline` | list | yes when benchmark is present | Exactly one stage currently |

The pipeline-shaped schema is retained for future ordered multi-stage execution. The current execution boundary supports exactly one executable stage, so configurations and experiment locks containing two or more stages fail validation instead of silently executing only the first stage.

### `benchmark.pipeline[]`

| Key | Type | Required | Notes |
| --- | --- | --- | --- |
| `id` | string | yes | Unique stage id |
| `type` | string | yes | Stage implementation name |
| `assign_to` | mapping | yes | Exact-match selector |
| `tags` | mapping | yes | Must use `benchmark.*` namespacing for benchmark-owned tags |
| `config` | mapping | yes | Stage-local contract |

Benchmark `assign_to` supports only one exact-match `match` clause. Software-only `any_of` is not accepted for benchmark stages.

Known benchmark stage config contracts:

| Stage Type | Required Config Keys |
| --- | --- |
| `image_classification` | `frequency`, `duration`, `applications_per_worker`, `application_worker_cpu`, `application_worker_memory`, `application_endpoint_cpu`, `application_endpoint_memory` |
| `text_translation` | `frequency`, `duration`, `applications_per_worker`, `application_worker_cpu`, `application_worker_memory`, `application_endpoint_cpu`, `application_endpoint_memory` |
| `empty` | `sleep_time`, `applications_per_worker`, `application_worker_cpu`, `application_worker_memory` |
| `empty_kata` | `sleep_time`, `applications_per_worker`, `application_worker_cpu`, `application_worker_memory` |
| `mem_usage` | `applications_per_worker`, `application_worker_cpu`, `application_worker_memory` |
| `stress` | `stress_app_timeout`, `applications_per_worker`, `application_worker_cpu`, `application_worker_memory` |

Value rules:

- `applications_per_worker`, `duration`, `sleep_time`, `stress_app_timeout`: integer `>= 1`
- `frequency`
  - `image_classification`: integer `>= 1`
  - `text_translation`: number `> 0`
- CPU and memory sizing keys: number `>= 0.001`

Unknown config keys for known stage types fail fast.

The scoped `modules/benchmarks/image_classification/` procedure interprets `application_worker_cpu` and `application_endpoint_cpu` as CPU cores, and both memory options as GiB (2^30 bytes). It rounds CPU upward to whole millicpu and memory upward to whole bytes and records both declared and normalized allocations. The subscriber receives equal explicit CPU/memory requests and limits. Docker publishers receive the same canonical units. Historical launchers used `int(value * 1000) MiB`, and their results retain that conversion protocol. The new GiB policy follows the selected Figure 6 contract. [Selected figure contract](reproduction_inventory.md#br23-projects-and-case-manifest)

For the endpoint-local combined procedure, select benchmark `image_classification` with exactly one endpoint VM, both benchmark and `endpoint_runtime` assigned to that VM, no endpoint peer pairs and `applications_per_worker: 1`. Its `image_pins` contains exactly `combined`, with an immutable `source_ref` and `config_digest`; prepare/build that image through the existing classification helper's `combined` role. The owned container runs its baked command without network access. `application_endpoint_cpu` and `application_endpoint_memory` supply its actual CPU/GiB limits, and `CPU_THREADS` is `max(1, int(application_endpoint_cpu))`; existing worker options remain validated but do not create another component. `frequency * duration` determines the finite request count. Portable results preserve each indexed prediction and same-guest processing/latency interval, the observed unsorted fixture cycle, actual completion count and explicit Jammy kernel-point coverage or its absence. Offline `modules.benchmarks.image_classification.local_measurements.read_measurements(directory)` verifies bundle hashes and reproduces the untrimmed local metrics from raw records; it does not pool MQTT/HTTP timings. The private image build on `6ebfda8` and normal one-VM Jammy workflow on `dc4f688` are independently accepted bounded development results: sixty distinct samples, 300 exact prediction matches and one normal guest-kernel point. Scientific aggregation, publication and frozen-candidate acceptance remain separate open gates. See the [current plan](rework_kickoff.md) and [development evidence](rework_release_handoff.md).

The direct Mist procedure uses `image_classification` with one through ten disjoint explicit `infrastructure.network.endpoint_pairs`, exactly one selected subscriber and one publisher per pair, `endpoint_runtime` covering every endpoint and exactly `publisher`/`subscriber` image pins. Every participant belongs to exactly one configured pair; cross-ordered pairs preserve their explicit mapping. The subscriber uses the worker application allocation; its publisher uses the endpoint allocation. The single-pair artifact contract is unchanged. Multiple pairs record `groups.json`, separate `pair.<subscriber-vm-id>.*` native artifacts, per-subscriber/publisher counts and combined marginal measurements; all brokers become ready before sequential publisher starts and one common completion deadline. The offline FAST reader authenticates the configuration lock before accepting the backend, pair mapping and image pins. New executions retain kernel observations for both containers through the same observer as the local combined procedure: explicit Jammy guests can receive a verified point, Focal is unsupported for this observation, and clean exited/disappeared finite processes remain unobserved. Observed policy, ownership or OOM failures preserve raw evidence and fail the workload. The normal direct-pair pilot on `44ec041` is independently accepted for 150 completions, two guest-kernel points, distinct live configured VM shapes, selected-field links and owned cleanup. Three one-way clock-skew exclusions remain explicit. Ten-pair physical and scientific/frozen-candidate acceptance remain open; these points establish no calibrated one-way, continuous/peak, physical-host or exclusive-capacity claim.

The normal two-pair pilot on `4c15d29` is independently accepted for crossed mappings `3→2` and `4→1`, 300 total completions, four guest-kernel points, four live configured VM shapes, selected-field links and complete owned cleanup. Its preserved evidence and limits are recorded in the [current handoff](rework_release_handoff.md#grouped-mqtt-and-local-classification--november-16-2026); this supplies no ten-pair live or paper-case qualification.

Scoped classification rejects unsupported encodings before guest effects and reports the option key and reason. Rejected values include CPU below 0.01 cores, publisher memory below Docker's 6 MiB minimum, memory beyond signed 64-bit bytes and CPU beyond the safe signed 64-bit runtime conversion range. The CPU minimum follows the stock kubelet's 100000-microsecond CFS period and 1000-microsecond minimum quota. Other finite numeric inputs that meet the shared stage contract use the recorded upward rounding policy. VM capacity, runtime availability and kernel enforcement need separate qualification. [Kubernetes resources](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/) · [Docker resource validation and conversion](https://github.com/moby/moby/blob/v27.3.1/daemon/daemon_unix.go)

## Shipped Examples and Profiles

These shipped examples and profiles are regression-validated from disk by `tests/integration/test_example_configs.py`. A listed example is parser/profile coverage; release-certified runtime support is tracked separately in `docs/release_certification_matrix.md`.

Runnable experiment examples:

- `configs/experiments/bench_cloud.yaml`
- `configs/experiments/ops-serverless-retained-knative-seed.yaml`
- `configs/experiments/ops-serverless-retained-knative.yaml`
- `configs/experiments/bench_edge.yaml`
- `configs/experiments/bench_endpoint.yaml`
- `configs/experiments/benchmark_smoke/01_infra_k8s_three_vm.yaml`
- `configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml`
- `configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml`
- `configs/experiments/infra_only.yaml`
- `configs/experiments/network_validation/bench_net_4g.yaml`
- `configs/experiments/parity/qemu/01_infraonly_cloud.yaml`
- `configs/experiments/parity/qemu/02_infraonly_edge.yaml`
- `configs/experiments/parity/qemu/03_infraonly_endpoint.yaml`
- `configs/experiments/parity/qemu/04_infraonly_all.yaml`
- `configs/experiments/parity/qemu_endpoint_image/08_endpoint_image_classification.yaml`
- `configs/experiments/parity/qemu_endpoint_software/08_endpoint_runtime.yaml`
- `configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml`
- `configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml`
- `configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml`
- `configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml`
- `configs/experiments/parity/qemu_kubeedge_image/06_kubeedge_image_classification.yaml`
- `configs/experiments/parity/qemu_kubeedge_software/06_kubeedge_software.yaml`
- [Historical standalone Mist 07_mist_image_classification.yaml](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configs/experiments/parity/qemu_mist_image/07_mist_image_classification.yaml)
- [Historical standalone Mist 07_mist_software.yaml](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configs/experiments/parity/qemu_mist_software/07_mist_software.yaml)
- `configs/experiments/smoke/infra_one_vm.yaml`
- `configs/experiments/smoke/network_netperf_two_vm.yaml`
- `configs/experiments/smoke/software_k8s_two_vm.yaml`
- `configs/experiments/template.yaml`

Shipped environment and software profiles:

- `configs/profiles/environment/local-qemu-cpupin-delete-on-exit.yaml`
- `configs/profiles/environment/local-qemu-cpupin.yaml`
- `configs/profiles/environment/local-qemu-delete-on-exit.yaml`
- `configs/profiles/environment/local-qemu-netperf-ip101.yaml`
- `configs/profiles/environment/local-qemu-netperf.yaml`
- `configs/profiles/environment/local-qemu.yaml`
- `configs/profiles/environment/template.yaml`
- `configs/profiles/software/endpoint-runtime.yaml`
- `configs/profiles/software/k8s-endpoint-runtime.yaml`
- `configs/profiles/software/k8s-observability-endpoint-runtime.yaml`
- `configs/profiles/software/k8s-knative135.yaml`
- `configs/profiles/software/k8s.yaml`
- `configs/profiles/software/kube-kata.yaml`
- `configs/profiles/software/kubecontrol.yaml`
- `configs/profiles/software/kubeedge-endpoint-runtime.yaml`
- `configs/profiles/software/kubeedge.yaml`
- [Historical standalone Mist mist-endpoint-runtime.yaml](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configs/profiles/software/mist-endpoint-runtime.yaml)
- `configs/profiles/software/none-edge.yaml`
- `configs/profiles/software/none-endpoint.yaml`
- `configs/profiles/software/none.yaml`
- `configs/profiles/software/template.yaml`

## Related Docs

- Planning/status: `docs/rework_kickoff.md`
- Parser/runtime design: `docs/configuration_restructuring_design.md`
- Software semantics: `docs/software_module_architecture_plan.md`
- Ansible/software install design: `docs/ansible_restructuring_design.md`
- Runtime phase flow: `docs/runtime_execution_pipeline.md`
- Operational test strategy: `docs/operational_testing_strategy.md`
