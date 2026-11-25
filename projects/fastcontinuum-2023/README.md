# FAST Continuum 2023 offline analysis

This project prepares offline analysis for [Continuum: Automate Infrastructure Deployment and Benchmarking in the Compute Continuum](https://atlarge-research.com/pdfs/2023-fastcontinuum-continuum.pdf), published at the First FastContinuum Workshop with ICPE in 2023. The repository's [citation](../../README.md#citation) records the publication. The preserved primary PDF has SHA-256 `98343c634ba2d89a1d22543db0e043c5ee6faaab0ee15b9e10de878abe5e05b7`.

The project accounts for 80 selected workflows across Figures 4–7. It supplies separate MQTT and HTTP offline numerical readers and mathematical regression fixtures. The HTTP path can render complete Figure 7 development observations. Each catalog case retains `runtime_ready: false` pending qualification of its topology, effective resource policy and directed links. Development evidence covers the initial Kubernetes classification slice, cold image comparison and bounded Knative pilots. [Development evidence](../../docs/rework_release_handoff.md#cold-comparison-and-packet-continuation--november-15-2026)

The catalog binds retained configuration bytes at commit `6879a42630a9f1d4ea6904c3236d93b5febb3e9f` and their maintained counterparts. `cases.json` records the source catalog and approved measurement plan hashes. These bindings establish source continuity. Original 2023 binary, image and output provenance remains open. The literal declarations contain experiment settings, while the exact source hashes also bind historical host names and address selectors.

## Figure 4 cloud development case

Copy [the canonical cloud case](r01-f04-qemu-cloud.yaml) to a private input directory. Supply a qualified Jammy QEMU environment, the pinned stock Kubernetes 1.27 and endpoint runtime software profile, and the accepted flower publisher and subscriber OCI leaf and config pins under `benchmark.config.image_pins`. Point `use` at those private profiles. Reserve a fresh allocation for seven guests and 20 vCPUs/64 GiB before host overhead. Set `cpu_pin: false`, `delete_on_exit: true` and netperf in the private environment, and record one initial development deployment through the ordinary CLI. [Host workflow](../../docs/smoke_runner_isolation.md)

```sh
python3 continuum.py /path/to/private/r01-f04-qemu-cloud.yaml --output-dir /path/to/private/results
```

The case assigns two consecutive publishers to each worker. At 5 Hz for the historical application default of 300 seconds, the nominal demand is 1,500 images per publisher, 3,000 per worker and 6,000 overall. The 15.13671875 GiB worker allocation preserves the historical 15,500 MiB request bytes. The current Job sets matching requests and limits. The publisher's 2-CPU Docker budget is separate from its two-vCPU VM's half quota and the effective capacity needs native readback. The selected 7.5 Mbit/s cloud–endpoint link follows Figure 4. The legacy 4g default was 7.21 Mbit/s. Record the Jammy cohort, licensed flower inputs, native links and resource observations, achieved counts and rates, and teardown. The first native run and scientific qualification remain due.

## Figure 4 edge development case

Copy [the canonical edge case](r01-f04-qemu-edge.yaml) to a private input directory and replace its `use` references with private profiles, following the cloud workflow above. Reserve five fresh Jammy guests: one 4-vCPU/16-GiB controller, two 2-vCPU/8-GiB edge workers at full quota and two 2-vCPU/4-GiB endpoints at half quota, totaling 12 vCPUs/40 GiB before host overhead. The private QEMU environment must select `guest_release: "22.04"`, `cpu_pin: false`, `delete_on_exit: true` and `netperf: true`, with an exclusive runtime root and separately admitted address blocks.

Start the private software profile from [KubeEdge with endpoint runtime](../../configs/profiles/software/kubeedge-endpoint-runtime.yaml). Supply the exact seven stock Kubernetes v1.27.0 image pins and the Flannel manifest hash from the accepted stock profile. The current [KubeEdge module](../../modules/software/kubeedge/runtime_assets.py) adds four pinned v1.22.0/provider images to the seven stock and two Flannel images, for thirteen software images; endpoint runtime adds no orchestrator images. This selects the maintained KubeEdge implementation rather than the historical binary cohort. Put the accepted A3 `publisher` and `subscriber` pins below in the private experiment's `benchmark.config.image_pins`.

The ordinary managed runtime derives subscriber/publisher groups `2→4` and `3→5` from VM order. Do not add direct `endpoint_pairs`: those belong to the separate endpoint-pair backend. This selects two publishers, one per worker, following Figure 4 rather than the archive's four publishers. At 3 Hz for 300 seconds, nominal demand is 900 images per publisher and worker, 1,800 overall. Each worker Job has matching requests and limits of 1.5 CPUs and 7.32421875 GiB, preserving 7,500 MiB. Each publisher Docker budget is 2 CPUs/4 GiB, separately from the endpoint VM's half quota. Edge–endpoint shaping selects 7.5 ±2.5 ms at 7.21 Mbit/s; cloud–endpoint shaping selects 45 ±5 ms at 7.5 Mbit/s. The other directed profiles retain the 4g preset. Record native resources, links, actual counts/rates and teardown; these static inputs establish no effective-policy or scientific qualification.

```sh
python3 continuum.py /path/to/private/r01-f04-qemu-edge.yaml --output-dir /path/to/private/results
```

## Figure 4 Mist development case

Copy [the canonical Mist case](r01-f04-qemu-mist.yaml) to private inputs and replace its `use` references. Select four fresh Jammy endpoint VMs: two 2-vCPU/8-GiB processing workers at full quota and two 2-vCPU/4-GiB publishers at half quota, totaling 8 vCPUs/24 GiB before host overhead. Use `cpu_pin: false`, `delete_on_exit: true`, `netperf: true`, an exclusive runtime root and separately admitted addresses. The private software profile contains only `endpoint_runtime`, assigned to all endpoint VMs; do not select Kubernetes or the legacy Mist software module. Supply the accepted A3 subscriber and publisher pins below in the private experiment.

The resolved workers are VM 1 and VM 2, explicitly paired with publishers VM 3 and VM 4. Each direction selects 7.5 ±2.5 ms at the archived 4g rate of 7.21 Mbit/s. This follows the agreed Figure 4 two-sender interpretation rather than the archived four senders, retaining the larger worker sizing represented by the historical edge slots as endpoint processing VMs. At 3 Hz for the recovered 300-second default, nominal demand is 900 images per pair and 1,800 overall. Each subscriber has a Docker limit of 1.5 CPUs/7.5 GiB, preserving the historical `--cpus=1.5 --memory=7.5g`; publishers use 2 CPUs/4 GiB, separately from their VM half quota. This Docker memory encoding differs from the Edge Job's 7,500-MiB request.

`application_worker_processes: 2` preserves the historical subscriber multiprocessing/TFLite process count passed through `CPU_THREADS=edge_cores`. It changes no CPU limit. This optional positive integer is supported only by direct paired classification, cannot exceed any selected worker VM's core count, and feeds both launch and readiness. Omission retains the existing CPU-derived count. Native inspect verifies the configured environment; FAST analysis binds an explicitly selected total `worker_processes: 4` to the authenticated paired lock. Effective process/resource/link evidence, producer provenance, achieved counts/rates and teardown remain necessary; this input supplies no native or scientific qualification.

```sh
python3 continuum.py /path/to/private/r01-f04-qemu-mist.yaml --output-dir /path/to/private/results
```

## Figure 4 endpoint-local development case

Copy [the canonical endpoint-local case](r01-f04-qemu-endpoint.yaml) to a private input directory. Its private QEMU environment selects one fresh 2-vCPU/4-GiB Jammy guest at quota 0.5, `cpu_pin: false`, `delete_on_exit: true` and `netperf: false`. Network emulation is disabled. The private software profile contains only the endpoint runtime module; the broader endpoint software profile's extra `none` module does not belong to this one-module local contract.

```yaml
schema_version: 1
kind: ContinuumSoftware
software:
  modules:
    - id: endpoint-runtime
      type: endpoint_runtime
      assign_to:
        match:
          cluster: endpoint-1
      config: {}
```

Supply only the accepted `combined` pin below under the private experiment's `benchmark.config.image_pins`. The current local runtime selects one combined container on VM 1, uses the 2-CPU/4-GiB endpoint allocation, sets `CPU_THREADS=2` and Docker network mode `none`, and selects 900 local records at 3 Hz for 300 seconds. The 2-CPU/4-GiB worker options are required shared-schema placeholders, with no separate subscriber allocation. The VM's half quota remains separate from the application budget. This retains local processing/latency measurements without inventing MQTT peers or network probes; it does not qualify the whole historical case.

```sh
python3 continuum.py /path/to/private/r01-f04-qemu-endpoint.yaml --output-dir /path/to/private/results
```

### Private cached classification inputs

Use the accepted A3 publisher/subscriber exports and the separately accepted combined A export from the same private classification cache. [The development handoff](../../docs/rework_release_handoff.md#cold-comparison-and-packet-continuation--november-15-2026) records their evidence and limits. Materialize each preserved OCI archive in the executor's private image cache, verify its archive SHA-256, and set `source_ref` to `oci-archive:/absolute/private/cache/image.oci.tar@sha256:<runnable-leaf>` with the corresponding `config_digest: sha256:<config>` below. The path is an operator-supplied existing file, not a public download location. Keep private profiles, archives and host allocation details out of Git. The workload pins consume preserved exports without requiring another workload-image build.

| Role | Runnable leaf SHA-256 | Config SHA-256 |
| --- | --- | --- |
| A3 publisher | `554ba1575dca03269db21dd9fceaff82ec33a590e4f2e3f6977773bb0cf44312` | `c3cd6df128cb39a3b1e0037b2e4084bfc05bb52b10de9f52e1f0ea07811d4d7f` |
| A3 subscriber | `144b42bc19b0a33b0b4718e901b9ea59bde451f65a9b43d05d1da94cea1e0d62` | `683376a55bf0f91731e17e12f99775b257bf4ec290548395c7339714a25f8359` |
| Combined A | `2c35ee400d07d2962341d1c4d7f31fa99fd4543b04742e49b69064deb4de3378` | `b93916b6bca601a38ffebb289aea651bd28a6aae470055d0bd3b9632cf526654` |

The exact OCI archive SHA-256 values are publisher `fd6e5c1eeb91ab5ad2e83572eb41e4d87708460ca2392f718ccc73e69cf0b983`, subscriber `2b05dc9648fe5f73bad59fa8f3ffb39964fa51ee6dfba89f3435cc7a20a0efcc` and combined `ddb0fda4bbf8f3edeec93d7e1991b7bfaef4d6bd45e6d53badc89205e9acc2ba`. The combined archive is preserved under `combined-image-6ebfda8`; it is not one of the two A3 MQTT builds. These identities retain the accepted cached input cohort without claiming another cold build, historical input equivalence or publication rights. All four Figure 4 examples still require their own normal native deployment and independent evidence review.

## Figure 5 endpoint scaling inputs

These nine canonical inputs preserve Figure 5 source topologies. Each case shares its source path, hashes, declarations and targets with the matching CCGRID case. Native and scientific qualification require live evidence under the selected study protocols. [CCGRID Figure 7 inputs](../ccgrid-2023/README.md#figure-7-endpoint-scaling-inputs)

Add `--endpoint-scaling-dir /path/to/fresh/scaling` to the existing analysis command for `EndpointScaling_load_development.pdf` and its JSON provenance sidecar. Select all nine cloud/edge 1/2/4/8 and endpoint-local cases, complete managed `load_percent` and `rtt_ms` measurements, local `local_latency_ms`, and explicit repetitions. The renderer requires one admitted producer cohort per timing family, equal photo/model fingerprints across families and distinct source/protocol-bound runs. Managed load uses the existing configured-interpreter denominator, which differs from the archived nominal VM-core denominator. Local load is independently derived per run as `100 * frequency_hz * processing_ms / 1000` from the native processing summary and replayed one-interpreter local policy, then aggregated with equal run weights. These are service-load estimates, not CPU utilization. Managed MQTT round trip and local combined latency retain their distinct definitions. The plot groups endpoint counts by cloud, edge and local on x, uses load bars on the left axis and latency lines on a separate log axis, connects only within each group, and marks horizontal 100/200/300 percent references. Both axes fit all plotted values. The sidecar retains per-run values, protocol, source, producer provenance and held qualification. Choose one render option per invocation. Outputs require a fresh directory separate from the report; scientific gates and CLI exit status remain unchanged.

| FAST canonical input | CCGRID case | Archived source |
| --- | --- | --- |
| [r01-f05-cloud-ep1](r01-f05-cloud-ep1.yaml) | `r02-f07-cloud-ep1` | `configuration/experiment_endpoint_scaling/cloud_endpoint1.cfg` |
| [r01-f05-cloud-ep2](r01-f05-cloud-ep2.yaml) | `r02-f07-cloud-ep2` | `configuration/experiment_endpoint_scaling/cloud_endpoint2.cfg` |
| [r01-f05-cloud-ep4](r01-f05-cloud-ep4.yaml) | `r02-f07-cloud-ep4` | `configuration/experiment_endpoint_scaling/cloud_endpoint4.cfg` |
| [r01-f05-cloud-ep8](r01-f05-cloud-ep8.yaml) | `r02-f07-cloud-ep8` | `configuration/experiment_endpoint_scaling/cloud_endpoint8.cfg` |
| [r01-f05-edge-ep1](r01-f05-edge-ep1.yaml) | `r02-f07-edge-ep1` | `configuration/experiment_endpoint_scaling/edge_endpoint1.cfg` |
| [r01-f05-edge-ep2](r01-f05-edge-ep2.yaml) | `r02-f07-edge-ep2` | `configuration/experiment_endpoint_scaling/edge_endpoint2.cfg` |
| [r01-f05-edge-ep4](r01-f05-edge-ep4.yaml) | `r02-f07-edge-ep4` | `configuration/experiment_endpoint_scaling/edge_endpoint4.cfg` |
| [r01-f05-edge-ep8](r01-f05-edge-ep8.yaml) | `r02-f07-edge-ep8` | `configuration/experiment_endpoint_scaling/edge_endpoint8.cfg` |
| [r01-f05-endpoint-local](r01-f05-endpoint-local.yaml) | `r02-f07-endpoint-local` | `configuration/experiment_endpoint_scaling/endpoint1.cfg` |

Copy a selected YAML to private inputs and replace its `use` aliases with private environment/software paths. Select a qualified Jammy QEMU environment with `guest_release: "22.04"`, `cpu_pin: true`, `delete_on_exit: true`, an exclusive runtime root and separately admitted addresses. Set `netperf: true` for cloud/edge and `netperf: false` for local. Start cloud software from [stock Kubernetes with endpoint runtime](../../configs/profiles/software/k8s-endpoint-runtime.yaml), edge from [KubeEdge with endpoint runtime](../../configs/profiles/software/kubeedge-endpoint-runtime.yaml), and local from the one-module endpoint runtime shape above. Supply exact accepted stock Kubernetes image pins, Flannel hash and backend-owned assets for managed software. Supply exact publisher/subscriber pins for cloud/edge or only the combined pin for local under `benchmark.config.image_pins`, using the preserved private classification inputs above. Keep private profiles, archives and allocations out of Git.

Cloud selects two 4-vCPU/4-GiB full-quota VMs, one controller and one worker. Edge selects one 4-vCPU/4-GiB full-quota cloud controller and one 2-vCPU/2-GiB edge worker at quota 0.75. Each managed case selects 1, 2, 4 or 8 endpoint VMs with 1 vCPU/1 GiB at quota 0.5. Worker requests and limits are 3.5 CPUs/3.41796875 GiB for cloud and 1.5 CPUs/1.46484375 GiB for edge, preserving 3,500 and 1,500 MiB respectively. Publisher Docker limits use the legacy defaults of 1 CPU/1 GiB. All inputs select one application per worker and 5 Hz for the recovered legacy default of 300 seconds. This configures 1,500 nominal images per publisher and 1,500, 3,000, 6,000 or 12,000 per managed worker. Select repetitions explicitly before collection.

Local selects exactly one 1-vCPU/1-GiB VM at quota 0.5 and one combined container with a 1-CPU/1-GiB budget. Its required worker fields are placeholders. Every input retains `emulation: true` and the unmodified `4g` preset. The single local guest yields zero directed links and uses `netperf: false`. Set `protocol.local_policy` to the combined budget in this case when selecting results. Record effective VM and container resources separately.

The first archived cloud case explicitly declares `docker_pull = True`; both catalogs preserve that source provenance. The maintained workflow selects `registry_refresh: missing` with immutable pins, without claiming to reproduce a mutable historical registry pull. Use the ordinary CLI with the completed private input and preserve its resolved lock, producer bindings, effective resources/links, achieved counts/rates and teardown before proposing qualification.

```sh
python3 continuum.py /path/to/private/r01-f05-cloud-ep1.yaml --output-dir /path/to/private/results
```

## Figure 6 latency and application allocation inputs

The 55 canonical `r01-f06-lat{000,010,…,100}-cpu{050,100,200,400,800}.yaml` inputs bind the eleven archived latency levels and five paired application CPU/memory levels in `cases.json`. Copy the selected YAML to private inputs and replace its `use` aliases with private Jammy QEMU and stock Kubernetes plus endpoint-runtime profiles, following the Figure 5 private-input workflow above. Supply the exact software assets and publisher/subscriber image pins. Select `guest_release: "22.04"`, `cpu_pin: true`, `delete_on_exit: true`, an exclusive runtime root and separately admitted addresses. Pinning is a selected policy because these archived cases omit it. Keep private profiles, archives and allocations out of Git.

Each cell uses two full-quota 9-vCPU/9-GiB cloud VMs, one controller and one worker, plus four 1-vCPU/1-GiB endpoints at quota 0.5. The six guests total 22 vCPUs and 22 GiB before host overhead. The worker application receives matching CPU and GiB allocations of 0.5, 1, 2, 4 or 8. The historical launcher encoded memory as `int(value * 1000)` MiB. Publishers use 1-CPU/1-GiB Docker budgets independently of their VM half quota. All cells select one application per worker and 5 Hz for the recovered 300-second application default, yielding 1,500 nominal images per publisher and 6,000 per worker. Select repetitions explicitly before live collection.

Nonzero-latency inputs enable the archived 4g preset. In both directions, cloud–endpoint links use the archived one-way delay, jitter equal to one tenth of that delay and preset throughput of 7.21 Mbit/s. Other directed profiles retain the preset. Set `netperf: true` in these private environments to collect network observations. The zero-latency archive omits emulation. Its YAML selects `emulation: false` and its private environment selects `netperf: false` for the unshaped baseline. Record effective resources and links, process counts, achieved counts and rates, and teardown for each cell. The archived `docker_pull = True` remains source provenance. The current workflow uses `registry_refresh: missing` with immutable pins. Whole-case native and scientific qualification remain due.

```sh
python3 continuum.py /path/to/private/r01-f06-lat010-cpu050.yaml --output-dir /path/to/private/results
```

## Run the offline reader

From the repository root, with the qualified development dependencies present, run `PYTHONPATH=. python3 -B projects/fastcontinuum-2023/analysis.py selection.json report.json`. Choose a fresh output path. Exit status 2 means one or more catalog cases are missing or incomplete. The report accounts for all 80 cases. Empty selection `{"schema_version": 1, "cases": {}}` produces a complete inventory of missing cases. The CLI performs offline receipt verification and numerical analysis.

A selection is a project input. Its `cases` object maps exact catalog IDs to objects containing `protocol`, `protocol_sha256`, `repetitions`, `metrics` and `runs`. Declare and preserve the selection before collecting live data, including an explicit repetition count. `protocol_sha256` is the raw hexadecimal SHA-256 of UTF-8 `json.dumps(protocol, sort_keys=True, separators=(",", ":"))`. Each selected run supplies `run_id`, relative `directory`, raw hexadecimal `result_sha256`, `evidence` and `producers`. Receipt references contain `path` relative to the selection directory and raw hexadecimal `sha256`. Use contained regular paths. The reader rejects symlinks and parent traversal. The existing `load_result_bundle` verifies the portable result, artifact bytes, observed images, placements, acceptance and cleanup. Deployment teardown must have succeeded. Run IDs must be unique within and across cases. Equal numeric measurements remain separate observations.

The protocol contains exact `case`, `source_sha256` matching the catalog's `current_source_SHA256`, the exact catalog `required_decisions` array as `decisions`, `resolved_inputs`, `placements`, `observed_images`, `expected_component_counts`, `configured_demand` and `worker_processes`. The observation fields `resolved_inputs`, `placements`, `observed_images`, `expected_component_counts` and `configured_demand` use the existing procedure/result shapes and are compared with actual bundle content. Duration, frequency, publisher/worker counts and completion counts must agree with the source case and native marginal expectations. Use positive integers for the total concurrent interpreter/process count `worker_processes` across admitted workers and the load helper's publisher count. Effective-policy qualification must establish the selected concurrency. A run's hash-pinned `evidence` object contains exact `run_id`, `result_sha256`, `lock_sha256` and `protocol`. These hashes bind the reviewed inputs. Receipt authorship and the truth of physical observations require separate authentication and review.

`producers` maps each observed workload role to references named `expected` and `observed`, plus the expected `producer_revision` and complete expected `files` map. The reader consumes the existing `ContinuumClassificationBuildInputs` and `ContinuumClassificationBuildObservation` receipts. Their expected hash, role, platform, source revision, complete file map and actual image leaf/config must match. Publisher inputs comprise its 60 named JPEGs and source. Subscriber inputs comprise its model, labels and source. The reader reuses this producer inventory. The study owner must authenticate and review the separately pinned receipts to establish independent build provenance. Exact file sets establish set identity. The MQTT publisher’s unsorted `os.listdir` send order remains unobserved. Model/data distribution notices require their own closure alongside framework licensing. Original numerical equivalence remains open.

For HTTP images, logical `function` and `publisher` roles bind the existing `function` and `http_publisher` build receipts respectively. Their packaged component paths are `src/application/image_classification/src/knative_function.py` and `src/application/image_classification/src/knative_publisher.py`, with the packaged `knative_protocol.py` fingerprint retained for each producer. HTTP receipts require the versioned licensed fixture; historical ImageNet fallback, unknown roles and mixed producer families reject. The existing complete file-map, source-revision, leaf/config, manifest, photo attribution and model/label checks remain in force. Queue-proxy and pause remain separately owned backend inputs and gain no workload-producer qualification from this reader. HTTP invocation extraction checks the deterministic manifest sample sequence. Producer binding alone does not enable Figure 7 case admission or scientific figures.

The existing `producer_binding` API separately admits exactly one `combined` image with its `combined` build receipts and packaged `src/combined.py`. It requires the versioned licensed fixture, all sixty photo and two model/label fingerprints, the flower notice and all six model/label notice files declared in the checked-in input manifest. Mixed producer families, missing or changed required assets/notices and contradictory source/build/image identities reject. This supplies the producer-input handoff for the accepted local container. The report integration below reuses its separate `local_measurements.py` numerical reader; producer admission grants no whole-case physical or scientific qualification.

The FAST endpoint-local case and three CCGRID local cases use measurement backend `local_combined`. Their report path reuses exact local CSV/metadata re-extraction and the combined producer binding. Select only `local_processing_ms` and `local_latency_ms`; processing covers preparation, preprocessing and inference, while latency covers generation through completion on the same guest, including queue time. Each raw nanosecond interval is rounded to four-decimal milliseconds before its independent 5–90-percent rank trim. Local timing and input cohorts remain separate from MQTT and HTTP. Explicitly selected independent runs receive equal weight; one selected deployment leaves between-run standard deviation unavailable rather than supplying error bars. All four whole-case physical/scientific gates remain held.

Local selections retain the common case/source/decisions, resolved-input, placement, observed-image and per-run evidence fields and add a complete `protocol.local_policy`. It must exactly replay the authenticated lock and every literal archived VM, pinning, network and frequency value. Where the archive omits memory, preset or duration, the selected value remains explicit rather than being labelled a historical default. The following example selects 300 seconds and Jammy guests for the half-quota endpoint case; it is an input example, not collected evidence. Full-quota normalization selects its matching VM quota and application budget. The earlier development pilot's disabled pinning and emulation cannot satisfy the endpoint-scaling cases that explicitly require both.

```json
{
  "vm_cores": 1,
  "vm_memory_gib": 1.0,
  "vm_cpu_quota": 0.5,
  "application_cpu_millicores": 500,
  "application_memory_bytes": 536870912,
  "cpu_pin": true,
  "guest_release": "22.04",
  "network_emulation": true,
  "wireless_preset": "4g",
  "netperf": false,
  "frequency_hz": 5,
  "duration_seconds": 300
}
```

Effective kernel resources, directed links and whole-case backend qualification remain open gates in the catalog and report. Their admission requires a reviewed physical evidence contract. Cross-host one-way data remain unavailable pending a reviewed run/image/window-bound clock contract that establishes appropriate synchronization and uncertainty. Local RTT/service/load use their local-clock evidence. Scientific figures require whole-case native bindings and physical qualification. The Figure 7 option renders complete numerical development observations with those gates held. Synthetic fixtures support offline mathematical and renderer validation.

## Metrics and limits

Selected metric names are `service_ms`, `queue_ms`, `rtt_ms`, `one_way_ms`, `preparation_ms`, `payload_bytes` and `load_percent`. One-way remains unavailable under the current clock contract. The reader re-extracts `samples.csv` and `measurement.json` from their SHA-bound native Docker/CRI artifacts using the procedure's existing parser and requires exact equality. Per-series completeness governs each selected metric. Valid RTT summaries remain available when a selected one-way or queue metric is unavailable. The procedure's conservative `study_data_complete: false` describes observations missing from that procedure. Project completeness evaluates separately authenticated producer evidence and each metric's requirements. `observations_complete` describes the selected native/source-bound numerical observations. Physical study qualification remains a separate gate.

RTT/service/load retain their local-clock requirements. One-way data require appropriate cross-host clock evidence even when every sample is positive. Queue is the local monotonic enqueue-to-post-get duration, including IPC/serialization, and uses one guest kernel's clock across processes. Ordinals locate marginal observations. Network message identities and message-ID equivalence remain unestablished by numeric completion counts.

Each marginal is independently sorted and trimmed at `[floor(.05*N):floor(.90*N)]`, with the upper bound exclusive. This is a rank trim. Worker service and one-way values round ns to ms at four decimals before sorting. Publisher times trim raw ns and then convert to ms. Payload bytes remain untrimmed. Empty trims, excluded samples and count mismatches make the affected metric unavailable. Components receive equal weight within a run, then complete distinct run means receive equal weight across repetitions. Reported between-run standard deviation uses `ddof=0` and includes its run count. Endpoint/worker samples belong to their containing run. Preserve raw native bundles and marginal counts alongside reports. This mean/population-standard-deviation policy declares the new study procedure. Recovery of the original unspecified repetition protocol remains open.

`load_percent` is `100 * frequency_hz * publisher_count / ((1000 / mean_service_ms) * worker_processes)`. It measures demand divided by a wall-service capacity estimate and can exceed 100%. CPU usage and achieved/offered throughput require their own observations. Wall service already reflects quota effects, so use that service value directly in the capacity estimate. Native recorder event-spacing windows describe logging observations. Exact publish/ack windows remain unobserved. Whole-container duration includes startup, idle time and completion polling. RTT measures source-stamp-to-reply after file read, preparation overlaps that interval, and service ends before reply setup. A measured end-to-end decomposition would require additional pairing and timer-boundary evidence alongside the independently trimmed marginals.

The historical provider helper labels `reverse = L-B-P-A`, queue residual `int(A-reverse)` and communication residual `int(2*reverse)` as unpaired derived quantities from independent minima. It preserves negative residuals. Direct queue time requires the local queue observation, while these formulas retain their historical-derived interpretation.

Catalog decisions expose the paper/config differences. Figure 4 Edge/Mist selects two senders, one per worker, at 3 Hz. The archive declares four senders. Figure 6 distinguishes 9 CPU/9 GiB VMs from paired application allocations and selects application memory in GiB (`2^30` bytes). The historical conversion uses `int(value*1000)` MiB. Zero-latency files omit network emulation, so their future effective network treatment needs an explicit choice and qualification. Absent literal settings remain unspecified. The stock cloud path supports one controller, one through ten workers and up to forty publishers in equal nonempty contiguous VM-order groups of at most eight per worker. Legacy single-worker results retain `subscriber`; grouped results use distinct `subscriber.<vm_id>` components and exact per-worker completion expectations. Normal cloud multi-worker, single-VM local and one/two-pair Mist development proofs have passed independent review. Direct Mist admits one through ten disjoint explicit pairs, preserving the configured mapping; ten-pair physical, edge-backend and whole-study qualification remain open. Each distributed paper case requires evidence from its own simultaneous deployment.

Grouped stock MQTT results retain each worker's native Job, image, resource, kernel and command artifacts under a distinct `worker.<vm_id>` role/path prefix, alongside the combined CSV and measurement metadata. `groups.json` records the exact contiguous publisher mapping and the sequential-start policy. All brokers are ready before any publisher starts, and every publisher group starts before completion waiting under a shared deadline; this does not establish simultaneous starts or sustained offered rate. Offline selection verifies the group mapping and both per-worker and total completion counts. The numerical reader reconstructs the recorded CSV component-block order before exact native re-extraction, preserving legacy CSV bytes independently of canonical JSON key order. Complete numerical observations still leave the catalog's whole-case effective-policy, backend and scientific gates held.

## Figure 7 prospective protocol

The offline analysis CLI can render development observations from all twelve compatible HTTP cells. Each cell needs one deployment and a complete numerical observation verified against its native bundle, lock, protocol and producer inputs. Use a fresh figure directory under an existing parent.

```sh
PYTHONPATH=. python3 projects/fastcontinuum-2023/analysis.py /path/to/private/selection.json /path/to/private/report.json --figure7-dir /path/to/private/new-figure7
```

The command writes `figure7.pdf` and `figure7-values.json`. The table retains plotted milliseconds, source hashes, run and evidence bindings, input cohort, selected settings and held gates. The PDF plots 1/2/4/8 endpoints on a log2 axis with separate 2/4/8-vCPU curves and labels the Knative and flower60 inputs. One deployment per cell leaves between-run uncertainty unavailable. The CLI exits 2 while any catalog case is missing or held, including when it successfully renders this development figure.

The twelve canonical `r01-f07-knative-ep{1,2,4,8}-cpu{2,4,8}.yaml` inputs select separate cloud-controller and cloud-worker clusters in that order. Copy a selected input to private storage and replace its `use` aliases with private profiles. Keep Kubernetes and Knative assigned to the whole cloud tier and endpoint runtime assigned to the endpoints. Kubernetes assigns the first cloud VM as controller and the second as worker. Function affinity selects the worker. Set `guest_release: "22.04"`, `cpu_pin: true`, `delete_on_exit: true` and `netperf: true` in the QEMU environment with an exclusive runtime root and separately admitted addresses. The archived inputs omit pinning. Each YAML uses the unmodified 4g preset and `registry_refresh: missing` with immutable pins. [Pinned Kubernetes 1.35 and Knative profile](../../configs/profiles/software/k8s-knative135.yaml)

Supply the `305dec5` corrected function and `612b790` HTTP publisher pins under `benchmark.config.image_pins`. Use `source_ref: oci-archive:/absolute/private/cache/image.oci.tar@sha256:<runnable-leaf>` with the matching `config_digest`. Verify the function export SHA-256 `1535be607c90e87dd23f6e841cfef0d25efac8a4167280b503bed32ad782ff4d` and publisher export SHA-256 `a6a7eac2bfbb43809adf6b2515cec94f8fc3e38c53a2ff02717e69415e272b8d` before using the private cache. [HTTP image and development evidence](../../docs/rework_release_handoff.md#cold-comparison-and-packet-continuation--november-15-2026)

| Role | Runnable leaf SHA-256 | Config SHA-256 |
| --- | --- | --- |
| function | `81338afaf8c749a006f07cf525db45e2613af0a897e3c3cc429c721d522ceb9c` | `2484ccabc3da6443b51dd5197080d6e2886835d839827ac9f803e323f8d99c83` |
| publisher | `ce7c90e00367203c653f8ef05f9345b67f0bfe017852d86a38024d3f7f8a40cc` | `63096830f26700821999af80e37a54217d4c0c12521e3fecd8a47d19ab3d7249` |

The smallest selected worker is 2 vCPUs/2 GiB. One function and queue sidecar request 1.1 CPUs and 1 GiB + 100 MiB before guest and platform overhead. Their limits are 1 CPU/1 GiB for the function and 1 CPU/256 MiB for the sidecar. Two replicas exceed the smallest worker's CPU allocation at those requests, so record pending replicas as well as Ready replicas under the five-replica ceiling. The accepted development proof used a 4-vCPU/8-GiB controller. The 2-vCPU/4-GiB controller requires its own backend, resource, directed-link and producer evidence before study qualification.

```sh
python3 continuum.py /path/to/private/r01-f07-knative-ep1-cpu2.yaml --output-dir /path/to/private/results
```

The twelve `r01-f07-knative-ep{1,2,4,8}-cpu{2,4,8}` entries preserve the literal historical OpenFaaS declarations and input hashes. Retrieve each original configuration from Git with `git show <source_commit>:<source>` using the catalog revision and case path. Knative replaces OpenFaaS and the licensed flower subset replaces the historical ImageNet inputs. Selected workers receive 2/4/8 vCPUs and 2/4/8 GiB; the archived uniform cloud-VM memory is 4/6/10 GiB. Preserve the archived controller and endpoint VM sizing separately, with function allocation at 1 CPU/1 GiB and publisher allocation at 0.5 CPU/0.5 GiB. Record the queue allocation independently. These are prospective selected inputs; configured resources require effective-policy evidence in each complete case.

Before collecting the sweep, select one fresh complete deployment per cell with 150 requests per endpoint at offered 5 Hz and at most one request in flight per endpoint. The corrected function creates and allocates its interpreter per invocation from startup-verified model/label bytes. Knative minimum scale is one and maximum scale five; five is a ceiling, and actual Ready, pending and terminating replicas must be retained. Keep endpoint-local HTTP round-trip and service intervals, endpoint completion rates and the enclosing controller-window rate separate. Finite publishers start sequentially, so a controller-window rate does not establish simultaneous or sustained offered load. The historical `Serverless.generate` driver enumerates one run per cell, but its wider historical repetition method is unestablished. One selected fresh deployment supplies no between-run variance or error bars. This protocol does not claim historical numerical equivalence. The offline `read_knative_measurements(directory)` API now re-extracts the native publisher streams after portable artifact verification, binding each stream to its Docker identity, command, placement, configured limits and the invocation's Service Host header. It requires successful terminal state, empty stderr, matching participant coverage, one shared ingress route, and exact recomputation of stored endpoint/controller counts, rates and intervals. This numerical readback does not qualify function/queue/pause bindings, producer provenance, guest kernel limits, directed links or the whole case. The catalog CLI now connects this numerical reader and the reviewed producer bindings through offline replay of the exact closed study lock. It requires the catalog VM budgets, 22.04 guests, QEMU, the selected Kubernetes/Knative providers, fresh complete deployment with deletion, 4g shaping/netperf and the selected request/resource/scaling settings. Whole-case effective resource/link/backend qualification remains held, and no live sweep or graph is supplied.

HTTP selections replace the MQTT-only count/demand/process protocol fields with the exact catalog `selected_protocol` object and require `repetitions: 1`. Select only `http_round_trip_ms`, `service_ms`, `endpoint_achieved_hz_mean` or `controller_group_achieved_hz`. Both HTTP timing metrics trim each endpoint's raw nanoseconds at the same rank bounds before conversion to milliseconds, then average endpoint means equally; they do not use the MQTT worker rounding rule. Endpoint completion rates are averaged separately from the enclosing controller-group rate. The report preserves endpoint intervals, the controller interval, marginal counts and limitations. Single-deployment `std_ddof0` is null and between-run variance is explicitly unavailable. `input_cohorts` keeps HTTP and MQTT producer comparisons separate; incompatible inputs invalidate their own measurement family. The compatibility field `input_cohort` retains its old shape when only one family is selected and is null for a combined report.

## Offline validation

Run `PYTHONPATH=. python3 -B -m unittest tests.unit.test_fastcontinuum_analysis tests.unit.test_ccgrid_analysis`. Fixtures use fake native bytes and the real portable bundle writer/parser. They exercise exact catalog pins, trimming/equal values, negative residuals, load, duplicate/run completeness, native re-extraction, per-metric requirements, producer/image binding and held qualification gates. These checks establish offline numerical and receipt consistency. Fresh scientific results and backend qualification remain open.
