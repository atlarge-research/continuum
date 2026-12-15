# YAML configuration reference

Start with the [one-VM walkthrough](developer_walkthrough.md) or a [study guide](projects/README.md). The [shipped inventory](#shipped-examples-and-profiles) includes transitional inputs and operator-copy templates. Use [migration notes](migration_notes.md) for old configurations. Check runtime claims in `docs/release_certification_matrix.md`.

## File Model

`python3 continuum.py <experiment>.yaml --output-dir /absolute/private/results` reads three mappings, each with integer `schema_version: 1` and its own `kind`. Keys must be unique strings. Quote VM IDs used as keys, guest releases and values YAML might turn into booleans or dates. The [resolver](../input/configuration/resolve_experiment.py) rejects recursive aliases, nonfinite numbers and unknown core fields.

| Kind | Contents |
| --- | --- |
| `ContinuumExperiment` | `use.environment`, `use.software`, `run`, `infrastructure` and exactly one `benchmark` mapping if that phase is selected |
| `ContinuumEnvironment` | `provider.name: qemu` and host-specific `provider.config` |
| `ContinuumSoftware` | `software.modules` list, including `[]` for an ordinary infrastructure-only run |

Both profiles are required. Use existing absolute paths or explicit experiment-relative files. For a name, lookup tries the experiment directory and then the repository root, each as written, with `.yaml` and with `.yml`. Then it tries `configs/profiles/<kind>/<name>.yaml` under the repository and finally under `~/.continuum/`. Check the three paths and hashes in `experiment_lock.json` for shadowed profiles.

### Choose phases

`run.targets` is a nonempty list without duplicates. Resolution orders phases as below. The [coordinator](../modules/pilot_execution.py) further limits execution.

| Targets | Execution conditions |
| --- | --- |
| `[infrastructure]` | Fresh VM deployment. For the special prepared seed, set `run.prepare_for_resume: true` with the complete stock software intent and retain the guests. |
| `[infrastructure, software]` | Fresh software deployment. A retained successful seed can supply a compatible benchmark. |
| `[infrastructure, software, benchmark]` | Fresh complete workflow. Select the required software and set `delete_on_exit: true`. |
| `[software]` | Continue the prepared infrastructure seed with deletion disabled. |
| `[benchmark]` | Authenticate one successful software predecessor and verify its live deployment. Use the same private results root. |

The prepared infrastructure and software-only route requires one cloud controller, one cloud worker, one or two endpoints, exactly `kubernetes` and `endpoint_runtime` covering their respective VMs, nine software image pins, no shaping or netperf and `delete_on_exit: false`. A fresh software seed has its own module-specific limits. The resolver rejects fresh benchmark execution without software. A combined `[software, benchmark]` continuation parses but the coordinator rejects it. Only infrastructure-only preparation can opt into `prepare_for_resume`. Same revision, base path, topology and software are mandatory for resume. The operator verifies the revision. See [retained evidence and teardown](runtime_execution_pipeline.md#continuation-and-cleanup).

### Describe VMs and links

Supply a nonempty `infrastructure.clusters` list. Each cluster needs a unique `id`, `tier` (`cloud`, `edge` or `endpoint`) and `resources.vms`. Use an integer `count` and an optional `spec` mapping. Counts can be zero at resolution. For populated clusters the defaults are `cores: 1`, `memory_gb: 1`, `cpu_quota: 1` and zero `storage_read_mbps` and `storage_write_mbps`. Specify actual allocations. Positive core counts are integers. Other values must be finite and nonnegative. The [QEMU generator](../infrastructure/qemu/generate.py) requires positive memory, rounding GiB upward to whole KiB while leaving the resolved input unchanged. Disk limits are decimal MB/s, with zero unlimited. Verify quotas, capacity, pinning and workload requirements separately.

VM IDs start at 1 in lexicographic cluster-ID order and then by zero-based index within the cluster. Each cluster retains its own spec even within a tier. Recheck all placement, pair and selector bindings after changing IDs or counts.

`infrastructure.network` defaults to `emulation: false`, `wireless_preset: 4g` and empty `overrides`. Static emulation accepts `4g` or `5g`. Numeric overrides combine `cloud`, `edge`, `cloud_edge`, `cloud_endpoint` or `edge_endpoint` with `_latency_avg`, `_latency_var` or `_throughput`. Location strings are `cloud_location` and `edge_location`. For `endpoint_pairs` give distinct positive endpoint `first_vm_id` and `second_vm_id`, each used once, with complete `forward` and `reverse` profiles. Each has `delay_ms`, `jitter_ms` and positive `rate_mbps` in native traffic-control ranges. Nonzero jitter requires positive delay. Verify [effective links](NETWORK.md) or select [trace replay](#br23-replay-trace-declarations).

### Configure the QEMU environment

Use explicit operator-approved values under `provider.config`. Parser defaults do not reserve resources.

- Set `base_path` to an existing dedicated workspace, empty for first use. Follow the [cache rules](qemu_cache_contract.md) for reuse. Keep private results separate. The default output is the sibling `<workspace-name>-results` with exclusive invocation directories.
- Set `ip.prefix`, `ip.middle` and `ip.middle_base` from the allocation. Defaults are `192.168`, `100` and `90`. The middle octets must be integers from 0 to 255. Defaults for `bridge` and `gateway` are `virbr0` and the first address of the configured workload subnet. Check the actual bridge, route, subnet and conflicts. Fresh producers reserve workload and base slots. Retained consumers reserve workload slots only.
- `cpu_pin`, `netperf` and `delete_on_exit` default to false. `guest_release` defaults to Focal `"20.04"`. Select `"22.04"` explicitly for Jammy. Use `external_physical_machines` for workers and, if specifying `placement`, map every quoted VM ID to `local` or an exact worker entry. Enforce [account exclusion and host admission](smoke_runner_isolation.md#canonical-multi-host-admission) across base paths.
- Under `tools` use absolute local paths for `guest_python_bundle` and `guest_python_manifest`, `regctl` for consumed images and `flannel_manifest` for the selected Kubernetes stack. Only consumed inputs are opened. The runtime verifies content and members, records launcher and executable identity separately and applies an eight-GiB cold declared-blob limit.
- Set `run.registry_refresh` in the experiment to `missing` (default) or `all`. Without a namespace, the isolated registry needs a free loopback port. An operator-managed registry requires approval for the trusted service, assigned guests and staging under `registry_namespace`, for example `continuum/course`. The namespace organizes writes. Guest SSH forwards expose the API and close at run end. The controller uses `127.0.0.1` and integer `registry_port` from 1024 through 65535, default 5000. Changing port or namespace prevents resume.

### Select modules

Each software entry and the single benchmark need `id`, registered `type`, `assign_to` and a module-owned `config` mapping. Software IDs must be unique. At most one orchestrator can be selected. Only the benchmark accepts optional namespaced `tags`. Select software using `match: {cluster: cloud-1}` or a union such as `any_of: [{tier: cloud}, {tier: edge}]`. Every clause must match. Benchmarks use one `match` and can see software placement tags such as `role: worker`. See [assignment and dependency rules](software_module_architecture_plan.md).

Read the selected [software](../modules/software/) or [benchmark](../modules/benchmarks/) descriptor for required options, defaults, capabilities and pins. Runtime preflight also checks the topology and images. Immutable `image_pins` bind each role's `source_ref` and `config_digest`. Keep unpublished archives in owner-private storage and follow the [image contract](runtime_execution_pipeline.md#br23-workload-image-release).

### Monitoring

The module-owned `observability` runtime accepts `config: {}` and requires the whole assignment of exactly one bound `capability.observability_host` provider. The assigned cloud nodes comprise one controller and at least one worker. Its playbook runs on that controller. Image obligations and hostname affinity cover the assigned workers and the controller's node-exporter. Use kube-prometheus source commit `1155c2e69edc68938e6a6ad7a89355c7ddbba551`, its verified source-member inventory and eleven immutable Linux/AMD64 image/config pairs. Before application, the role requires the running Kubernetes server to report version 1.27. Source preparation verifies a size-limited HTTPS download in private temporary inputs, preserves setup CRD bytes and rewrites the eight known workload manifests. Before the first apply, the role requires absence of the monitoring namespace, every cluster-scoped and outside-monitoring write target, and the operator's kubelet Service/Endpoints.

Inspect source, decoded controller responses, normalized checks and partial-failure receipts under the invocation’s private `software/module-<index>/` directory. Verify the [actual services and forwards](smoke_runner_isolation.md#observability-checks) and [remaining monitoring case](rework_release_handoff.md#classroom-and-monitoring).

## Image classification

For `image_classification` provide positive integer `frequency` and `duration`, `applications_per_worker: 1` and explicit `application_worker_cpu`, `application_worker_memory`, `application_endpoint_cpu` and `application_endpoint_memory`. Where the procedure admits it, `application_worker_processes` is a positive integer. Use CPU cores and GiB (2³⁰ bytes). Record upward rounding to whole millicpu and bytes. Earlier launchers converted `int(value * 1000)` MiB. Keep those results distinct. Reject CPU below 0.01 cores, publisher memory below 6 MiB and values outside safe signed 64-bit conversion ranges. The CPU floor accounts for the stock kubelet's 100000 μs CFS period and 1000 μs minimum quota. Preserve equal subscriber requests and limits. [Resource proof](runtime_execution_pipeline.md#reuse-for-measurement-and-analysis) · [Classification images](applications/image_classification.md)

| Placement | Assignment and checks |
| --- | --- |
| Kubernetes | One controller and 1–10 workers, equal groups of 1–8 endpoints per worker, at most 40 total. Select all workers, with optional controller. Bind the exact `kubernetes` and `endpoint_runtime` assignments and pinned `publisher` and `subscriber` images. |
| Local combined | One endpoint, `endpoint_runtime` and benchmark on that VM, no pairs. Supply only `combined`. The baked command runs without network access under endpoint limits with `CPU_THREADS = max(1, int(application_endpoint_cpu))`. Worker options still validate. Require `frequency * duration` indexed predictions and same-guest intervals. Preserve the observed unsorted fixture cycle. Recompute separately from MQTT/HTTP with `modules.benchmarks.image_classification.local_measurements.read_measurements(directory)`. |
| Direct Mist | Use 1–10 disjoint explicit pairs, one subscriber and one publisher each, `endpoint_runtime` on all endpoints, benchmark selection on subscribers and both pins. Map worker allocation to subscriber and endpoint allocation to publisher. Preserve cross-ordered pairs. All brokers must be ready before sequential publisher starts under one deadline. Multiple pairs require `groups.json`, `pair.<subscriber-vm-id>.*` native artifacts and per-participant counts alongside marginal measurements. |

Authenticate backend, mapping and images from the lock. A Jammy kernel sample covers its observed process only. Focal lacks this check. Finite processes can exit before sampling. Preserve missing observations and raw failures, and fail on observed policy, identity or OOM violations. Separate rate, completion, timing and scientific qualification. [Results and limits](rework_release_handoff.md#workload-and-serving-evidence)

## BR23 KubeEdge development inputs

Use fresh Jammy, `kubeedge` across one cloud controller and 1–10 edge workers and `config.kube_version: v1.27.0` with seven stock Kubernetes pins. KubeEdge `v1.22.0` has a verified installer, four Linux/AMD64 image/config pairs and two pinned Flannel inputs. Edgecore advertises `v1.31.12-kubeedge-v1.22.0`. Keep ordinary kubelet stopped there, preserve the edge-host Mosquitto chart broker at `1.6.15` and retire bootstrap token copies on success or failure.

For classification use all three fresh phases, `endpoint_runtime` on endpoints and `image_classification` covering the edge workers with the two MQTT pins. The [runtime](../modules/benchmarks/image_classification/runtime.py) admits one edge with 1–8 endpoints, two with two, or ten with 20 or 40. Check the exact software and worker groups. The single-edge `407f2cf` count-based pilot matched printed predictions to six decimals. That comparison leaves direct request pairing unproven. See [larger cases](rework_release_handoff.md#fast-and-ccgrid).

Bind Ready node identities, addresses and versions, Pod owners, placement, images, CRI containers and pause sandboxes. Node-owned file-backed static Pods use matching `config.mirror` and `config.hash` to bind native UIDs. Controller-owned Pods retain API UIDs. Completed fixed init containers need API exit zero, consistent container IDs and native immutable leaf/config verification on the assigned guests. Their processes may already be gone. Running containers and pause sandboxes require native identity checks. Treat query failures as failures.

## BR23 Knative development inputs

The selected serverless backend is Knative Serving. The historical OpenFaaS rows keep their original coverage. See [development results and failures](rework_release_handoff.md#workload-and-serving-evidence) before inferring support from an admitted shape.

**Platform.** Select `knative` over the complete assignment of its Kubernetes provider, one cloud controller plus workers. Use QEMU `guest_release: "22.04"`, Kubernetes `v1.35.0` and pinned containerd 2.3.6. Supply explicit Linux/AMD64 pins for `activator`, `autoscaler`, `controller`, `webhook`, `queue-proxy`, `kourier-controller` and `envoy`. The fresh controller action binds the three verified upstream YAML members, checks six deployment chains and the Kourier Service and EndpointSlice. Kubernetes owns `kube-system` and `kube-flannel`. Knative verifies its own namespaces. The read-only retained verifier reconstructs installed references from the authenticated predecessor, checks existing platform, provider and guest identities and uses one 180-second query budget without pulling, applying or repairing.

**Procedure.** Match the whole Knative assignment. Select `endpoint_runtime` covering the publishers. Give all four application CPU and memory values as for [classification](#image-classification). The Service uses the Knative Pod Autoscaler, concurrency metric, target one and container concurrency one. Functions run on assigned workers with separate queue-proxy requests and limits.

| Benchmark | Admitted shape and defaults | Required pins |
| --- | --- | --- |
| `knative_image_classification` | 1–2 workers, 1–8 endpoints, `min_scale: 1` and `max_scale` from 1–5, both default 1. Defaults are `count: 150`, `frequency_hz: 5`, `timeout_seconds: 300`, `threads: 1`. | Map the [image helper](applications/image_classification.md) roles `function` and `http_publisher` to benchmark `function` and `publisher`. Preserve `asset_manifest_sha256` and `backend: knative`. |
| `knative_signal_classification` | One worker, one endpoint, fixed one replica. Defaults are 32 requests, 5 Hz offered and 300 seconds. Omit `threads` to keep the persistent CPU command. | Use the [SIGNAL](projects/edgeless-signal.md#normal-knative-pilot) function and publisher exports. Bind `input_set`, `reference_sha256`, `model_sha256` and `recipe_sha256`. Verify the tracked reference before effects and require those exact bytes as `references.json`. Distinguish `reference_agreement` from `invocation_dataset_label_accuracy`. |

**Route and load.** Use the controller IPv4 address and NodePort 31080 with the ready Service hostname under `continuum.test` as the HTTP Host header. Cluster-local URLs are rejected. Each endpoint must receive HTTP 200 and the ready body from `/healthz` before measurement. Retain `publisher-<vm_id>.route.http` without counting the probe. Prepare all containers before sequential starts. One group deadline includes start and observation RPCs. Require matched invocation and fixture identities for all endpoints. Preserve `publishers.json`, per-endpoint raw data, endpoint round trips and function-local durations. Report each rate and `controller_group_achieved_rate_hz` over the enclosing first-start to last-observed-completion interval. Avoid cross-host subtraction and claims of simultaneous offered load.

**Replicas.** Preserve `replicas.json` with sampled desired, active, Ready, pending and terminating counts. Verify Service, Configuration, Revision, Deployment, ReplicaSet and Pod ancestry, images, resources and worker affinity including pending and terminating Pods. Initial and final observations require a Ready replica. Bind each observed Ready Pod to native function, queue and pause identities. Reject replacement under fixed scaling. Validate all changes under autoscaling. One disappearing CRI read permits one fresh snapshot within the same deadline. Mismatches fail. Report pending capacity without enlarging published budgets.

**Kernel observations.** `kernel_resources.json` samples function, queue and publisher containers. Verify native container, PID, start time, cgroup-v2 hierarchy and ancestor caps. Retain usage counters and compare CPU limits with the allocation. Retain requested memory bytes and compare the kernel limit after guest page-size rounding. Only identified process disappearance permits bounded resampling or an explicitly unobserved short publisher. Transport and validation errors fail. Distinguish point observations from continuous health, peaks and exclusive capacity.

**Endpoint packages.** The shared recipe checks the selected Mosquitto version after refreshing package metadata before retrying a fetch. Defaults are [Jammy](https://packages.ubuntu.com/jammy/mosquitto) `2.0.11-1ubuntu1.2` and Focal `1.6.9-1`. Explicit role overrides remain possible. Retained checks use the authenticated prior guest release without upgrades.

### Seven-VM retained Knative release case

Only after [final admission and every earlier live gate](rework_milestone_release_plan.md#5-exact-candidate-acceptance), run `ops-serverless-retained-knative`. Prepare the [seed](../configs/experiments/ops-serverless-retained-knative-seed.yaml), [benchmark](../configs/experiments/ops-serverless-retained-knative.yaml) and [pinned profile](../configs/profiles/software/k8s-knative135.yaml). These operator-copy templates preserve the [historical shape](release_evidence_qemu_openfaas_image_2026-07-08.md) with a different backend and licensed fixture. The [case contract](reproduction_inventory.md#knative-serverless-qualification-for-br23) owns qualification.

1. Supply `~/.continuum/configs/profiles/environment/ops-serverless-retained-env.yaml` from a QEMU profile. Set `guest_release: '22.04'`, `cpu_pin: true`, `delete_on_exit: false` and `netperf: false`. Leave emulation disabled. Provide a dedicated workspace, actual bridge and gateway, assigned workload and base ranges, guest Python bundle and manifest, regctl and the exact Flannel manifest. Keep machine values private.
2. Use the same-login node3 worker in `external_physical_machines`. Place VM IDs `"1"`–`"4"` on `local` (node4 controller, two workers and first endpoint) and `"5"`–`"7"` on that exact worker entry (three endpoints). Keep the same configured absolute workspace spelling on both owners. Verify each actual root. The three cloud VMs each need six vCPUs, 4 GiB and quota 1. Each endpoint needs two vCPUs, 2 GiB and quota 0.5. Check at least 20 local and six remote representative cores and 20 GiB total guest memory. [Host admission](smoke_runner_isolation.md#canonical-multi-host-admission)
3. Copy both templates together. In the consumer replace only the two `/REPLACE_WITH_PRIVATE_INPUT/` archive locators. Preserve the exact leaf/config pins for the corrected `305dec5` function and `612b790` publisher, archive parent ownership and mode `0700`, Kubernetes `v1.35.0`, Serving/Kourier `1.24.0` and Flannel pins. Verify archives normally. Never substitute an unverified registry name.
4. Use the qualified launcher on the same reviewed revision for both CLI invocations below. The seed omits the benchmark mapping. Preserve its successful receipt and both locks. Require the same resume fingerprint, paths, topology, placement and software. After read-only verification, stage and forward the full software-plus-benchmark image set, including pause and queue-proxy, within the declared-blob budget.

```sh
python3 continuum.py /private/inputs/ops-serverless-retained-knative-seed.yaml --output-dir /private/results
python3 continuum.py /private/inputs/ops-serverless-retained-knative.yaml --output-dir /private/results
```

Require all three Kubernetes nodes Ready, working routes from all four endpoints and 150 matched results each (600 total). Keep 5 Hz offered per endpoint, one in-flight request/thread, one CPU and 1 GiB application budgets and fixed one replica. The 900-second group deadline bounds completion. Record actual rates without assuming 30 seconds or aggregate 20 Hz. Remove invocation-owned publishers and the Service namespace while retaining all seven guests. Verify UUIDs, owners, disks, boot and SSH bindings, placement and unrelated inventory on both hosts. Keep the result and retention receipts. Teardown requires separate authority.

## BR23 replay trace declarations

Use fresh QEMU guests with at least one endpoint and at least one cloud or edge guest. Enable `infrastructure.network.emulation` and set `provider.config.delete_on_exit: true` in the environment. Leave endpoint pairs and retained phases unset. Replay shapes traffic in both directions between each endpoint and the selected cloud and edge guests. Management SSH and outbound traffic to other destinations use their ordinary routes. All five fixed presets and a supplied pair have development runs covering cloud and edge peers and an SSH bypass observation. Frozen-candidate qualification remains due. [Development evidence](rework_release_handoff.md#networking-and-translation)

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

## Shipped examples and profiles

[Inventory test](../tests/integration/test_example_configs.py) requires every tracked experiment and profile YAML path here. [Inventory policy](configuration_inventory.md) also covers templates. The test uses private-equivalent fixtures for the six operational cases and selected parity and Knative inputs. Others still exercise the legacy parser, including examples using `application` or `benchmark.pipeline`. Review [migration](migration_notes.md) before execution. Use the private [operational manifest](smoke_runner_isolation.md#scenarios-and-retained-results) for smoke runs.

### Experiments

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
- `configs/experiments/smoke/infra_one_vm.yaml`
- `configs/experiments/smoke/network_netperf_two_vm.yaml`
- `configs/experiments/smoke/software_k8s_two_vm.yaml`
- `configs/experiments/template.yaml`

### Environment and software profiles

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
- `configs/profiles/software/none-edge.yaml`
- `configs/profiles/software/none-endpoint.yaml`
- `configs/profiles/software/none.yaml`
- `configs/profiles/software/template.yaml`
