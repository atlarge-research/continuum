# R01 FAST Continuum 2023

[Source and YAML](../../projects/fastcontinuum-2023) · [Paper](https://atlarge-research.com/pdfs/2023-fastcontinuum-continuum.pdf) · [Citation](README.md#citation) · [Study requirements](../development/reproduction_inventory.md) · [Progress](../rework_kickoff.md) · [Development evidence](../development/rework_release_handoff.md#fast-and-ccgrid)

The [catalog](../../projects/fastcontinuum-2023/cases.json) binds the paper PDF, measurement plan, source catalog and 80 workflows to historical (`6879a42630a9f1d4ea6904c3236d93b5febb3e9f`) and maintained configuration bytes. Recover a literal input with `git show 6879a42630a9f1d4ea6904c3236d93b5febb3e9f:configuration/experiment_provider/qemu_cloud.cfg`, substituting the case’s `source`. Original 2023 binary, image and output provenance remains open. The YAML files are operator templates. The catalog’s `runtime_ready: false` and `held_gates` record limits on physical qualification.

## Run the offline reader

From the repository root, choose a fresh report path. For a plot, choose one render option below and a fresh directory under an existing parent separate from the report. [CCGRID](ccgrid-2023.md) uses the same reader.

The report lists every case. `complete` means the selected observations are available and passed the reader’s checks. Check physical placement, applied limits and links separately. The CLI returns 0 for a successfully rendered figure with complete observations for its cases. Without a figure it checks the full catalog. Missing or incomplete cases in scope give exit 2 on a written report. For example, `{"schema_version": 1, "cases": {}}` reports 80 missing cases. Each renderer also requires the specific metrics listed below. If a render fails before writing the report, rerun without the render option to inspect the reasons.

```sh
PYTHONPATH=. python3 -B projects/fastcontinuum-2023/analysis.py selection.json report.json
PYTHONPATH=. python3 -B -m unittest tests.unit.project_cases.test_fastcontinuum_analysis tests.unit.project_cases.test_fastcontinuum_scaling \
    tests.unit.project_cases.test_fastcontinuum_inputs tests.unit.project_cases.test_ccgrid_analysis
```

### Selection and receipts

Choose the study protocol, metrics and repetitions **before** collection. Keep that decision and the observations that fill the following fields. See the [reader](../../projects/fastcontinuum-2023/analysis.py) and [fixture builders](../../tests/unit/fast_fixtures.py) for exact shapes.

1. Map each catalog ID under `cases` to `protocol`, `protocol_sha256`, `repetitions`, `metrics` and `runs`. Hash the UTF-8 bytes of `json.dumps(protocol, sort_keys=True, separators=(",", ":"))` as raw SHA-256 hex. Use a nonempty metric list without duplicates.
2. In `protocol` use the exact `case`, `source_sha256` from `current_source_SHA256` and `decisions` from `required_decisions`. Match `resolved_inputs`, `placements` and `observed_images` to every result. For MQTT add `expected_component_counts`, `configured_demand` and total positive integer `worker_processes` across all workers. Verify duration, frequency, concurrency, group and marginal counts. For HTTP substitute the catalog’s `selected_protocol` for those three MQTT fields. Local uses `local_policy` instead.
3. Each run has a distinct `run_id` across the report, `directory`, raw hex `result_sha256`, `evidence` and `producers`. Receipt references contain `path` and raw hex `sha256`. Use contained paths relative to the selection, without symlinks or parent traversal. The evidence JSON binds `run_id`, `result_sha256`, `lock_sha256` and `protocol`. Require verified portable artifacts, accepted completion and successful teardown.
4. Map each workload role in `producers` to `expected` and `observed` receipt references, `producer_revision` and complete expected `files`. For each licensed flower role also provide `asset_manifest` as a `path` and raw `sha256` reference to the exact packaged `src/classification-inputs.json` bytes. Require equality with [the tracked manifest](../../application/image_classification/src/assets/inputs.json). Omit that field for unversioned historical inputs. Match `ContinuumClassificationBuildInputs` to `ContinuumClassificationBuildObservation` by hash, platform, source, role, files and actual leaf/config. Authenticate authorship independently. Verify image use, effective kernel limits, links, backend and cleanup in each simultaneous deployment.

Use [classification inputs and notices](../applications/image_classification.md). Bind publisher photos and subscriber model/labels with their sources. Combined binds both sets, `src/combined.py`, the flower notice and six model/label notices. HTTP binds `knative_function.py` or `knative_publisher.py` plus `knative_protocol.py` in each packaged component. The logical HTTP publisher uses the `http_publisher` receipt. Combined and HTTP require the licensed fixture. Keep pause and queue-proxy under separate backend review. Photo set equality leaves unsorted MQTT send order unknown. HTTP checks manifest order. Compare `input_cohorts` by family. Incompatible identities invalidate that family and mixed reports set legacy `input_cohort` to null.

### Metrics and limits

Re-extract native Docker/CRI data and require exact agreement with stored CSV and metadata or HTTP measurements. Check `observations_complete` and each metric’s availability separately from procedure `study_data_complete`. A missing queue or one-way observation can leave valid RTT. Check actual execution and the quantities used in each figure.

- Sort each marginal independently and trim ranks `[floor(.05*N):floor(.90*N)]`, excluding the upper bound. Keep equal values. Empty trims, exclusions and count mismatches can invalidate a metric. Weight component means equally within each run and distinct run means equally across repetitions. Report population standard deviation (`ddof=0`) and run count. A single deployment cannot establish between-run variation. This aggregation is a study choice where historical repetitions remain unknown.
- MQTT `service_ms` and `one_way_ms` round ns to four-decimal ms before sorting. Trim `rtt_ms`, `preparation_ms` and `queue_ms` in ns before conversion. Leave `payload_bytes` untrimmed. Report one-way latency only with adequate cross-host clock evidence for the run, image and window. A missing one-way value does not invalidate local, RTT, service or queue measurements. Queue measures local monotonic enqueue through post-get, including IPC. RTT starts after file read, overlaps preparation and ends at reply. Service ends before reply setup. Ordinals and completion counts cannot pair messages. Preserve historical `reverse = L-B-P-A`, queue `int(A-reverse)` and communication `int(2*reverse)` as derived residuals of independent minima, including negatives.
- `load_percent = 100 * frequency_hz * publisher_count / ((1000 / mean_service_ms) * worker_processes)` estimates demand relative to wall-service capacity. It may exceed 100%. Service already reflects quota. Measure CPU utilization and achieved rates independently. Recorder spacing and whole-container time cannot reconstruct publish/ack windows.
- Local `local_processing_ms` covers preparation, preprocessing and inference. `local_latency_ms` covers generation through completion including queueing on the same guest. Round each ns interval to four-decimal ms before trimming. Keep local, MQTT and HTTP timing families separate. For one local or HTTP run `std_ddof0` is null.

## Prepare a private deployment

Use the 13 checked-in YAML files for Figures 4 and 5. For Figures 6 and 7, run the [generator](../../projects/fastcontinuum-2023/inputs.py) from the repository root. It expands the [Figure 6](../../projects/fastcontinuum-2023/figure6.yaml.in) and [Figure 7](../../projects/fastcontinuum-2023/figure7.yaml.in) templates into 67 YAML files in a new private directory. Choose an existing parent outside the checkout. The command refuses an existing output directory and starts no guests.

```sh
python3 projects/fastcontinuum-2023/inputs.py /path/to/private/fast-inputs
```

Follow [host admission](../guides/smoke_runner_isolation.md) and [configuration](../guides/configuration_reference.md#image-classification). Copy the chosen YAML, replace `use` with private profiles, use a fresh exclusive QEMU allocation with `guest_release: "22.04"`, `delete_on_exit: true` and `registry_refresh: missing`. Archived `docker_pull = True` remains source provenance. Select pinning and netperf per figure. Keep allocations, profiles, credentials and OCI archives outside Git. Save the lock, resources, links by direction, actual rates and counts, producer evidence and teardown.

```sh
python3 continuum.py /path/to/private/r01-f04-qemu-cloud.yaml --output-dir /path/to/private/results
```

- Start managed MQTT from [stock Kubernetes](../../configs/profiles/software/k8s-endpoint-runtime.yaml) or [KubeEdge](../../configs/profiles/software/kubeedge-endpoint-runtime.yaml) with endpoint runtime. Both routes require seven Kubernetes v1.27.0 pins and the Flannel manifest hash. The KubeEdge profile supplies them. Add them to a private copy for stock Kubernetes. With two Flannel and four [KubeEdge assets](../../modules/software/kubeedge/runtime_assets.py) the edge profile uses thirteen images. This is the maintained v1.22.0 KubeEdge cohort.
- Use only `endpoint_runtime` on all endpoints for direct Mist and local. For the one-VM local case, use this private software document. Worker budget fields remain required placeholders.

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

### Private cached classification inputs

Verify [preserved exports](../development/rework_release_handoff.md#workload-and-serving-evidence) before reuse. Under `benchmark.config.image_pins` supply `source_ref: oci-archive:/absolute/private/cache/image.oci.tar@sha256:<runnable-leaf>` and `config_digest: sha256:<config>`. Use both A3 roles for MQTT, only `combined` for local and the last two roles for HTTP. Combined A was preserved under `combined-image-6ebfda8` separately from A3. Reuse establishes no new cold build or distribution grant.

| Role | Runnable leaf SHA-256 | Config SHA-256 |
| --- | --- | --- |
| A3 publisher | `554ba1575dca03269db21dd9fceaff82ec33a590e4f2e3f6977773bb0cf44312` | `c3cd6df128cb39a3b1e0037b2e4084bfc05bb52b10de9f52e1f0ea07811d4d7f` |
| A3 subscriber | `144b42bc19b0a33b0b4718e901b9ea59bde451f65a9b43d05d1da94cea1e0d62` | `683376a55bf0f91731e17e12f99775b257bf4ec290548395c7339714a25f8359` |
| Combined A | `2c35ee400d07d2962341d1c4d7f31fa99fd4543b04742e49b69064deb4de3378` | `b93916b6bca601a38ffebb289aea651bd28a6aae470055d0bd3b9632cf526654` |
| HTTP function (`305dec5`) | `81338afaf8c749a006f07cf525db45e2613af0a897e3c3cc429c721d522ceb9c` | `2484ccabc3da6443b51dd5197080d6e2886835d839827ac9f803e323f8d99c83` |
| HTTP publisher (`612b790`) | `ce7c90e00367203c653f8ef05f9345b67f0bfe017852d86a38024d3f7f8a40cc` | `63096830f26700821999af80e37a54217d4c0c12521e3fecd8a47d19ab3d7249` |

| Export | OCI archive SHA-256 |
| --- | --- |
| A3 publisher | `fd6e5c1eeb91ab5ad2e83572eb41e4d87708460ca2392f718ccc73e69cf0b983` |
| A3 subscriber | `2b05dc9648fe5f73bad59fa8f3ffb39964fa51ee6dfba89f3435cc7a20a0efcc` |
| Combined A | `ddb0fda4bbf8f3edeec93d7e1991b7bfaef4d6bd45e6d53badc89205e9acc2ba` |
| HTTP function | `1535be607c90e87dd23f6e841cfef0d25efac8a4167280b503bed32ad782ff4d` |
| HTTP publisher | `a6a7eac2bfbb43809adf6b2515cec94f8fc3e38c53a2ff02717e69415e272b8d` |

## Figure 4 deployment cases

Disable CPU pinning. Use 300 seconds, one application per worker and 2-vCPU/4-GiB publishing or local VMs at half quota with separate 2-CPU/4-GiB container budgets. Enable netperf except for local. VM totals exclude host overhead.

| Case | Guests, vCPUs, GiB | Worker placement and nominal demand |
| --- | --- | --- |
| [Cloud](../../projects/fastcontinuum-2023/r01-f04-qemu-cloud.yaml) | 7, 20, 64 | One controller and two workers, each 4 vCPUs/16 GiB. Two consecutive publishers per worker at 5 Hz. Job 3.5 CPUs/15,500 MiB. 3,000 per worker. |
| [Edge](../../projects/fastcontinuum-2023/r01-f04-qemu-edge.yaml) | 5, 12, 40 | Controller 4 vCPUs/16 GiB, two 2-vCPU/8-GiB workers. Managed VM groups 2→4 and 3→5, no explicit pairs. Job 1.5 CPUs/7,500 MiB. 900 per worker at 3 Hz. |
| [Mist](../../projects/fastcontinuum-2023/r01-f04-qemu-mist.yaml) | 4, 8, 24 | Two 2-vCPU/8-GiB processing endpoints, explicit pairs 1→3 and 2→4. Docker 1.5 CPUs/7.5 GiB. Keep `application_worker_processes: 2` per worker for historical `CPU_THREADS` and `worker_processes: 4` in the protocol. 900 per pair at 3 Hz. |
| [Local](../../projects/fastcontinuum-2023/r01-f04-qemu-endpoint.yaml) | 1, 2, 4 | One combined container, `CPU_THREADS=2`, network mode `none`, emulation disabled. 900 local records at 3 Hz. |

For local select `local_processing_ms` and `local_latency_ms` with the `combined` image. Use the [local policy](#figure-5-endpoint-scaling-inputs) format with 2 vCPUs, 4.0 GiB, 2,000 millicores, 4,294,967,296 application bytes and 3 Hz. Set `cpu_pin`, `network_emulation` and `netperf` to false. The reader checks the Figure 4 input and trims each series independently. Report the observed rate separately from the requested 3 Hz.

Edge and Mist use the paper’s two senders despite four archived. Keep cloud–endpoint 45 ±5 ms at 7.5 Mbit/s, edge–endpoint and both directions of Mist pairs 7.5 ±2.5 ms at 7.21 Mbit/s. Other directed profiles follow 4g. Preserve differences between Docker GiB and Job MiB. For grouped stock MQTT retain `worker.<vm_id>` evidence, `subscriber.<vm_id>` components, `groups.json`, per-worker counts and original CSV block order. Legacy single-worker results use `subscriber`. Brokers precede all publisher starts. Sequential starts under a shared deadline establish no synchronized load.

Select `rtt_ms`, `service_ms` and `queue_ms` for MQTT with 6, 2 and 4 total worker processes for cloud, edge and Mist respectively. Use matching photo and model inputs for all four cases. For the QEMU subset of Figure 4, append `--figure4-dir /path/to/fresh/breakdown` to the [reader command](#run-the-offline-reader) to write `figure4.pdf` and the run values in `figure4-values.json`.

The plot shows measured end-to-end, processing and MQTT queue times. Communication is the signed remainder of mean RTT after service and queue, including reply overhead. Preparation overlaps RTT and cannot be subtracted in full. Local has no network and its queue estimate includes all time outside processing, including file access and IPC. These differences of trimmed means replace the historical independent minima and one-way estimates. They can be negative and cannot isolate network transit.

## Figure 5 endpoint scaling inputs

Share this mapping with [CCGRID Figure 7](ccgrid-2023.md#figure-7-endpoint-scaling-inputs). Keep CPU pinning and unmodified 4g on. Enable netperf except for the single local guest with zero directed links. Use a full-quota 4-vCPU/4-GiB controller, one cloud worker of that size or one 2-vCPU/2-GiB edge worker at 0.75 quota. Jobs request and limit 3.5 CPUs/3,500 MiB or 1.5 CPUs/1,500 MiB respectively. Each endpoint has 1 vCPU/1 GiB at half quota and a 1-CPU/1-GiB application. At 5 Hz over 300 seconds expect 1,500 images per endpoint and up to 12,000 per worker.

| FAST canonical input | CCGRID case | [Archived source](https://github.com/atlarge-research/continuum/tree/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/configuration/experiment_endpoint_scaling) |
| --- | --- | --- |
| [r01-f05-cloud-ep1](../../projects/fastcontinuum-2023/r01-f05-cloud-ep1.yaml) | `r02-f07-cloud-ep1` | `cloud_endpoint1.cfg` |
| [r01-f05-cloud-ep2](../../projects/fastcontinuum-2023/r01-f05-cloud-ep2.yaml) | `r02-f07-cloud-ep2` | `cloud_endpoint2.cfg` |
| [r01-f05-cloud-ep4](../../projects/fastcontinuum-2023/r01-f05-cloud-ep4.yaml) | `r02-f07-cloud-ep4` | `cloud_endpoint4.cfg` |
| [r01-f05-cloud-ep8](../../projects/fastcontinuum-2023/r01-f05-cloud-ep8.yaml) | `r02-f07-cloud-ep8` | `cloud_endpoint8.cfg` |
| [r01-f05-edge-ep1](../../projects/fastcontinuum-2023/r01-f05-edge-ep1.yaml) | `r02-f07-edge-ep1` | `edge_endpoint1.cfg` |
| [r01-f05-edge-ep2](../../projects/fastcontinuum-2023/r01-f05-edge-ep2.yaml) | `r02-f07-edge-ep2` | `edge_endpoint2.cfg` |
| [r01-f05-edge-ep4](../../projects/fastcontinuum-2023/r01-f05-edge-ep4.yaml) | `r02-f07-edge-ep4` | `edge_endpoint4.cfg` |
| [r01-f05-edge-ep8](../../projects/fastcontinuum-2023/r01-f05-edge-ep8.yaml) | `r02-f07-edge-ep8` | `edge_endpoint8.cfg` |
| [r01-f05-endpoint-local](../../projects/fastcontinuum-2023/r01-f05-endpoint-local.yaml) | `r02-f07-endpoint-local` | `endpoint1.cfg` |

For every repetition include the portable `experiment.lock` artifact. Both studies use the FAST benchmark ID in the lock. Keep the selected study ID in the protocol and its evidence. The reader checks the configured VM sizes, placement, network, application, image references and digests before marking the lock replayed. A wrong interpreter count withholds load and the plot. Independent RTT and service measurements can remain available. Verify effective resources and links separately.

For local, match `protocol.local_policy` exactly to the closed lock and literal archive settings. Record selected values for omissions. Figure 5 uses the following policy. The earlier unpinned pilot with emulation disabled cannot stand in for it.

```json
{
  "vm_cores": 1,
  "vm_memory_gib": 1.0,
  "vm_cpu_quota": 0.5,
  "application_cpu_millicores": 1000,
  "application_memory_bytes": 1073741824,
  "cpu_pin": true,
  "guest_release": "22.04",
  "network_emulation": true,
  "wireless_preset": "4g",
  "netperf": false,
  "frequency_hz": 5,
  "duration_seconds": 300
}
```

Use `--endpoint-scaling-dir /path/to/fresh/scaling` for `EndpointScaling_load_development.pdf` and JSON provenance. Require all nine cases, one admitted cohort per family and matching photo/model fingerprints. Select managed `load_percent` and `rtt_ms` and local `local_latency_ms`. Managed load uses configured interpreters in place of historical nominal VM cores. Local load uses `100 * frequency_hz * processing_ms / 1000` per run with one interpreter. Plot grouped load bars with 100/200/300% references and log latency lines connected only within groups.

## Figure 6 latency and application allocation inputs

The 55 `r01-f06-lat{000,010,…,100}-cpu{050,100,200,400,800}.yaml` cases use a full-quota 9-vCPU/9-GiB controller and worker plus four half-quota 1-vCPU/1-GiB publishers, 22 vCPUs and 22 GiB in total. Pin CPUs by study choice. Pair worker CPU and GiB at 0.5, 1, 2, 4 or 8. The archive used `int(value * 1000)` MiB. Publishers have 1 CPU/1 GiB each. Expect 6,000 images per worker at 5 Hz per endpoint over 300 seconds.

Select a [generated input](#prepare-a-private-deployment) with zero delay for the unshaped case. Disable both emulation and netperf for that case. At positive delay, enable netperf and 4g with cloud–endpoint one-way delay in both directions, jitter one tenth of delay and 7.21 Mbit/s. Verify routing even without shaping. Check the [inventory](../development/rework_release_handoff.md#fast-and-ccgrid) before selecting more cells.

Use `--figure6-dir /path/to/fresh/figure6` for `LatencyCPUVariation_development.pdf` and JSON provenance. Require all 55, one MQTT cohort, authenticated lock replay including topology, process count and assignments, and complete positive finite `rtt_ms`. Keep load and selected queue measurements. If selected queue data is missing, the CLI still writes the RTT plot and returns 2. Plot delay against log RTT for the paired budgets. CPU and memory vary together.

## Figure 7 prospective protocol

Use the twelve `r01-f07-knative-ep{1,2,4,8}-cpu{2,4,8}.yaml` inputs. Replace archived OpenFaaS and ImageNet with [Kubernetes 1.35 and Knative](../../configs/profiles/software/k8s-knative135.yaml) on both ordered cloud clusters, endpoint runtime and the licensed flower fixture. Pin CPUs by study choice and enable 4g and netperf. The controller retains 2/4/8 vCPUs and 4/6/10 GiB. The worker selects 2/4/8 vCPUs and 2/4/8 GiB. Record this conversion from the paper’s GB and verify the smallest controller independently of the 4-vCPU/8-GiB pilot.

Use per-invocation interpreter allocation, worker affinity and 1–5 replicas. The function uses 1 CPU/1 GiB. Queue-proxy requests 0.1 CPU/100 MiB and limits 1 CPU/256 MiB. Two replicas exceed the smallest worker’s CPU budget. Keep Ready, pending and terminating counts. Each publisher has 0.5 CPU/0.5 GiB and offers 150 requests at 5 Hz with one in flight. Select `repetitions: 1` per fresh complete deployment. This follows the historical driver enumeration without assuming wider repetition or numerical equivalence.

`read_knative_measurements(directory)` checks native streams, Docker identity, command, placement, limits, terminal success, empty stderr, participant coverage, Service Host header, common ingress and exact counts, rates and intervals. Trim each endpoint’s raw `http_round_trip_ms` and `service_ms` intervals before conversion and average endpoint means equally. Preserve `endpoint_achieved_hz_mean` separately from `controller_group_achieved_hz` across sequential starts.

```sh
PYTHONPATH=. python3 -B projects/fastcontinuum-2023/analysis.py selection.json report.json --figure7-dir /path/to/fresh/figure7
```

Require all twelve complete HTTP observations including `http_round_trip_ms` and one compatible cohort. `figure7.pdf` plots log2 endpoint counts against latency by worker size. `figure7-values.json` preserves source, input, run, protocol and evidence bindings and the outstanding qualification gates.
