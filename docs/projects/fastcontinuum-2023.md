# R01 FAST Continuum 2023

[Source and YAML](../../projects/fastcontinuum-2023) · [Paper](https://atlarge-research.com/pdfs/2023-fastcontinuum-continuum.pdf) · [Citation](README.md#citation) · [Study requirements](../development/reproduction_inventory.md) · [Progress](../rework_kickoff.md) · [Development evidence](../development/rework_release_handoff.md#fast-and-ccgrid)

The [catalog](../../projects/fastcontinuum-2023/cases.json) binds the paper PDF, measurement plan, source catalog and 80 workflows to historical (`6879a42630a9f1d4ea6904c3236d93b5febb3e9f`) and maintained configuration bytes. Recover a literal input with `git show 6879a42630a9f1d4ea6904c3236d93b5febb3e9f:configuration/experiment_provider/qemu_cloud.cfg`, substituting the case’s `source`. Original 2023 binary, image and output provenance remains open. The YAML files are operator templates. The analysis reports complete, incomplete and missing observations for the runs you select.

## Run the offline reader

From the repository root, choose a fresh report path. For a plot, choose one render option below and a fresh directory under an existing parent separate from the report. [CCGRID](ccgrid-2023.md) uses the same reader.

The report lists every case. `complete` means the selected observations are available and passed the reader’s checks. Check physical placement, applied limits and links separately. The CLI returns 0 for a successfully rendered figure with complete observations for its cases. Without a figure it checks the full catalog. Missing or incomplete cases in scope give exit 2 on a written report. For example, `{"schema_version": 2, "cases": {}}` reports 80 missing cases. Each renderer also requires the specific metrics listed below. If a render fails before writing the report, rerun without the render option to inspect the reasons.

```sh
PYTHONPATH=. python3 -B projects/fastcontinuum-2023/analysis.py selection.json report.json
PYTHONPATH=. python3 -B -m unittest tests.unit.project_cases.test_fastcontinuum_analysis tests.unit.project_cases.test_fastcontinuum_scaling \
    tests.unit.project_cases.test_fastcontinuum_inputs tests.unit.project_cases.test_ccgrid_analysis
```

### Selection and receipts

Choose cases and repetitions before collection. Put `selection.json` in a private directory with the [build receipts and packaged input manifest](../applications/image_classification.md) and complete result directories. Each listed directory contains `result.json` and its artifacts, including the experiment lock. Keep all paths relative to the selection, with no symlinks or parent traversal.

```json
{
  "schema_version": 2,
  "asset_manifest": "build/combined/src/classification-inputs.json",
  "producers": {
    "combined": {"expected": "build/combined/expected.json", "observed": "build/combined/observed.json"}
  },
  "cases": {
    "r01-f04-qemu-endpoint": ["runs/local-unpinned"],
    "r01-f05-endpoint-local": ["runs/local-pinned"]
  }
}
```

Use your actual paths. Each list gives the distinct deployments for that case. Add `publisher` and `subscriber` under `producers` for MQTT, `http_publisher` and `function` for Knative, each with its own `expected` and `observed` paths. Use the same licensed photo and model inputs. The [reader](../../projects/fastcontinuum-2023/selection.py) chooses metrics by figure, reads the settings from the first deployment, checks subsequent runs against them and records hashes in the report. Verify the origin of the files independently. A hash calculated during analysis identifies the bytes read.

Keep earlier version 1 selections with their protocol, run and producer receipts intact. The reader still checks their pinned hashes. Within a report, run IDs must be unique and each measurement family must have compatible inputs. The MQTT photo set leaves send order unknown. HTTP checks manifest order. Check pause and queue-proxy separately for Knative.

### Metrics and limits

The reader re-extracts native Docker or CRI data and checks agreement with stored CSV and metadata or HTTP measurements. Check `observations_complete` and each metric’s availability separately from procedure `study_data_complete`. A missing queue or one-way observation can leave valid RTT. Check actual execution and the quantities used in each figure.

- Sort each marginal independently and trim ranks `[floor(.05*N):floor(.90*N)]`, excluding the upper bound. Keep equal values. Empty trims, exclusions and count mismatches can invalidate a metric. Weight component means equally within each run and distinct run means equally across repetitions. Report population standard deviation (`ddof=0`) and run count. A single deployment cannot establish between-run variation. This aggregation is a study choice where historical repetitions remain unknown.
- MQTT `service_ms` and `one_way_ms` round ns to four-decimal ms before sorting. Trim `rtt_ms`, `preparation_ms` and `queue_ms` in ns before conversion. Leave `payload_bytes` untrimmed. Report one-way latency only with adequate cross-host clock evidence for the run, image and window. A missing one-way value does not invalidate local, RTT, service or queue measurements. Queue measures local monotonic enqueue through post-get, including IPC. RTT starts after file read, overlaps preparation and ends at reply. Service ends before reply setup. Ordinals and completion counts cannot pair messages. Preserve historical `reverse = L-B-P-A`, queue `int(A-reverse)` and communication `int(2*reverse)` as derived residuals of independent minima, including negatives.
- `load_percent = 100 * frequency_hz * publisher_count / ((1000 / mean_service_ms) * worker_processes)` estimates demand relative to wall-service capacity. It may exceed 100%. Service already reflects quota. Measure CPU utilization and achieved rates independently. Recorder spacing and whole-container time cannot reconstruct publish/ack windows.
- Local `local_processing_ms` covers preparation, preprocessing and inference. `local_latency_ms` covers generation through completion including queueing on the same guest. Round each ns interval to four-decimal ms before trimming. Keep local, MQTT and HTTP timing families separate. For one local or HTTP run `std_ddof0` is null.

## Prepare a private deployment

Use the 13 checked-in YAML files for Figures 4 and 5. For Figures 6 and 7, run the [generator](../../projects/fastcontinuum-2023/inputs.py) from the repository root. It expands the [Figure 6](../../projects/fastcontinuum-2023/figure6.yaml.in) and [Figure 7](../../projects/fastcontinuum-2023/figure7.yaml.in) templates into 67 YAML files in a new private directory. Choose an existing parent outside the checkout. The command refuses an existing output directory and starts no guests.

```sh
python3 projects/fastcontinuum-2023/inputs.py /path/to/private/fast-inputs
```

Follow [host admission](../guides/smoke_runner_isolation.md). Put the case and private copies of the profiles together outside Git. Set `use.environment: ./environment.yaml` and `use.software: ./software.yaml` in the experiment. Keep `run.registry_refresh: missing`. The archived `docker_pull = True` describes the original source.

Start `environment.yaml` from the [Jammy profile](../../configs/profiles/environment/local-qemu-22.04.yaml). Configure a [fresh QEMU allocation](../guides/configuration_reference.md#configure-the-qemu-environment), set `delete_on_exit: true` and select `cpu_pin` and `netperf` per figure. Supply the guest Python bundle and manifest, `regctl` and, for managed clusters, `flannel_manifest` under `provider.config.tools`. Cache the [pinned registry image](../../infrastructure/owned_registry.py) in Docker.

| Placement | Prepare `software.yaml` | `benchmark.config.image_pins` |
| --- | --- | --- |
| Cloud | Use [Kubernetes 1.27.0 with endpoints](../../configs/profiles/software/k8s-endpoint-runtime.yaml) unchanged. | `publisher`, `subscriber` |
| Edge | Use [KubeEdge 1.22.0 with endpoints](../../configs/profiles/software/kubeedge-endpoint-runtime.yaml) unchanged. | `publisher`, `subscriber` |
| Mist | In [endpoint runtime](../../configs/profiles/software/endpoint-runtime.yaml) replace the software module’s `assign_to.match` with `{tier: endpoint}`. Keep the benchmark assigned to `processing-endpoints`. | `publisher`, `subscriber` |
| Local | Use the endpoint runtime profile unchanged. Keep the worker budget placeholders in the input. | `combined` |
| Knative | Use [Kubernetes 1.35 with Knative](../../configs/profiles/software/k8s-knative135.yaml). The installer also fetches [pinned manifests](../../modules/software/knative/runtime_assets.py) over HTTPS. | `publisher` from the `http_publisher` build, `function` |

After [pinning the workload](#private-cached-classification-inputs), use the ordinary CLI. Save the lock, resources, links by direction, actual rates and counts, producer evidence and teardown with each result. Keep the full directory containing `result.json` for the [selection](#selection-and-receipts).

```sh
python3 continuum.py /path/to/private/r01-f04-qemu-cloud.yaml --output-dir /path/to/private/results
```

### Private cached classification inputs

For new runs use the matching `04a91ccd` MQTT pair or local combined image below, or the two HTTP images for Knative. Obtain the exports and [build receipts](#selection-and-receipts) from an authorized operator. If you [build your own](../applications/image_classification.md#prepare-private-inputs), use your verified digests throughout the comparison. Preserve earlier results with their original builds. For the A3 and Combined A pins see `git show e5368344:docs/projects/fastcontinuum-2023.md`.

Under `benchmark.config.image_pins` supply `source_ref: oci-archive:/absolute/private/cache/image.oci.tar@sha256:<runnable-leaf>` and `config_digest: sha256:<config>`. Use canonical absolute paths to regular files you own. Each immediate parent must also be yours with mode `0700`. Verify the archive hashes separately. Private verification grants no distribution rights.

| Role | Runnable leaf SHA-256 | Config SHA-256 |
| --- | --- | --- |
| MQTT publisher | `f00c89b5ad57396afd007f754b54bb3468a08d4a14e760e221a5c5a8ccedaddd` | `769314d85b804537543dc5d395c17077f67a9cd6b37cfbc92537ffa902bf426d` |
| MQTT subscriber | `547b9faf962ebe24f52847d47a4492a5997c1bcfd41c64888bb9f1d08dfb2ec9` | `90febb2d5671e8b9e3b7103f67f19f0e674433ebd89d85d73688c2285473179d` |
| Local combined | `9c92e944b00a58dc47ebb9b40a0627809ab8077be34fbb2b8e63f6b39c75ac65` | `11955d4a98fc5ab897596f28ef04b26fecc2246e13c730bb870d0da50e9c6707` |
| HTTP function (`305dec5`) | `81338afaf8c749a006f07cf525db45e2613af0a897e3c3cc429c721d522ceb9c` | `2484ccabc3da6443b51dd5197080d6e2886835d839827ac9f803e323f8d99c83` |
| HTTP publisher (`612b790`) | `ce7c90e00367203c653f8ef05f9345b67f0bfe017852d86a38024d3f7f8a40cc` | `63096830f26700821999af80e37a54217d4c0c12521e3fecd8a47d19ab3d7249` |

| Export | OCI archive SHA-256 |
| --- | --- |
| MQTT publisher | `232c845dc69f63821d5a4751a11aeb82124bd196068ad24ecf788a225ec903ca` |
| MQTT subscriber | `636460f6b2befe6b30f6b30d1279a2e1f21f63b82eeed7fdbc11284c8290ab93` |
| Local combined | `14c5325d36c6ede24d522aab8382c69124fd179d1ec95d8330829c8e5b93f281` |
| HTTP function | `1535be607c90e87dd23f6e841cfef0d25efac8a4167280b503bed32ad782ff4d` |
| HTTP publisher | `a6a7eac2bfbb43809adf6b2515cec94f8fc3e38c53a2ff02717e69415e272b8d` |

## Figure 4 deployment cases

Disable CPU pinning. Use 300 seconds, one application per worker and 2-vCPU/4-GiB publishing or local VMs at half quota with separate 2-CPU/4-GiB container budgets. Enable netperf except for local. VM totals exclude host overhead.

| Case | Guests, vCPUs, GiB | Worker placement and nominal demand |
| --- | --- | --- |
| [Cloud](../../projects/fastcontinuum-2023/r01-f04-qemu-cloud.yaml) | 7, 20, 64 | One controller and two workers, each 4 vCPUs/16 GiB. Two consecutive publishers per worker at 5 Hz. Job 3.5 CPUs/15,500 MiB. 3,000 per worker. |
| [Edge](../../projects/fastcontinuum-2023/r01-f04-qemu-edge.yaml) | 5, 12, 40 | Controller 4 vCPUs/16 GiB, two 2-vCPU/8-GiB workers. Managed VM groups 2→4 and 3→5, no explicit pairs. Job 1.5 CPUs/7,500 MiB. 900 per worker at 3 Hz. |
| [Mist](../../projects/fastcontinuum-2023/r01-f04-qemu-mist.yaml) | 4, 8, 24 | Two 2-vCPU/8-GiB processing endpoints, explicit pairs 1→3 and 2→4. Docker 1.5 CPUs/7.5 GiB. Keep `application_worker_processes: 2` for historical `CPU_THREADS`, giving four processes in total. 900 per pair at 3 Hz. |
| [Local](../../projects/fastcontinuum-2023/r01-f04-qemu-endpoint.yaml) | 1, 2, 4 | One combined container, `CPU_THREADS=2`, network mode `none`, emulation disabled. 900 local records at 3 Hz. |

For local the reader selects `local_processing_ms` and `local_latency_ms` from the `combined` image. Keep `infrastructure.network.emulation: false`. Report the observed rate separately from the requested 3 Hz.

Edge and Mist use the paper’s two senders despite four archived. Keep cloud–endpoint 45 ±5 ms at 7.5 Mbit/s, edge–endpoint and both directions of Mist pairs 7.5 ±2.5 ms at 7.21 Mbit/s. Other directed profiles follow 4g. Preserve differences between Docker GiB and Job MiB. For grouped stock MQTT retain `worker.<vm_id>` evidence, `subscriber.<vm_id>` components, `groups.json`, per-worker counts and original CSV block order. Legacy single-worker results use `subscriber`. Brokers precede all publisher starts. Sequential starts under a shared deadline establish no synchronized load.

The reader selects `rtt_ms`, `service_ms` and `queue_ms` for MQTT with 6, 2 and 4 total worker processes for cloud, edge and Mist respectively. Use matching photo and model inputs for all four cases. For the QEMU subset of Figure 4, append `--figure4-dir /path/to/fresh/breakdown` to the [reader command](#run-the-offline-reader) to write `figure4.pdf` and the run values in `figure4-values.json`.

The plot shows measured end-to-end, processing and MQTT queue times. Communication is the signed remainder of mean RTT after service and queue, including reply overhead. Preparation overlaps RTT and cannot be subtracted in full. Local has no network and its queue estimate includes all time outside processing, including file access and IPC. These differences of trimmed means replace the historical independent minima and one-way estimates. They can be negative and cannot isolate network transit.

### Worked QEMU comparison

The [four development runs](../rework_kickoff.md#independent-development-runs) used Ubuntu 22.04 hosts with 20 physical cores and matching model and photo inputs. The table shows one run per placement, with component means in milliseconds. Local is the Endpoint bar. Values are rounded independently.

| Placement | Host and revision | Images processed | Processing | Queue | Communication | End-to-end |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Cloud | node3 `c5e4b3b` | 6,000 | 51.24 | 0.72 | 161.43 | 213.39 |
| Edge | node3 `c7a604ee` | 1,800 | 50.37 | 0.74 | 85.32 | 136.44 |
| Mist | node1 `c7a604ee` | 1,800 | 50.29 | 0.69 | 84.66 | 135.64 |
| Local | node3 `3f5d1e5e` | 900 | 29.18 | 7.62 | 0.00 | 36.80 |

From first to last logged send, the four Cloud publishers achieved 4.93–4.95 Hz each. The two Edge and two Mist publishers achieved 2.97–2.98 Hz each. Local generation averaged 2.97 Hz over the first to last generation timestamps.

Cloud has the largest communication residual, consistent with the direction in [Figure 4 and Section 4.3](https://atlarge-research.com/pdfs/2023-fastcontinuum-continuum.pdf#page=6). Local processing was faster here than on any offload target. The paper describes a constrained endpoint. The workload and timing definitions differ, and these runs mix hosts and revisions. The 0.79 ms gap between Edge and Mist cannot establish a stable ordering. This example covers QEMU only.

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

For every repetition include the portable `experiment.lock` artifact. Both studies use the FAST benchmark ID in the lock. Use the selected study ID in `cases`. The reader checks the configured VM sizes, placement, network, application, image references and digests before marking the lock replayed. A wrong interpreter count withholds load and the plot. Independent RTT and service measurements can remain available. Verify effective resources and links separately.

For local use the same half-quota endpoint VM with a 1-CPU/1-GiB `combined` container, 4g on and Netperf off. Keep the unpinned Figure 4 case separate.

Use `--endpoint-scaling-dir /path/to/fresh/scaling` for `EndpointScaling_load_development.pdf` and JSON provenance. Require all nine cases, one admitted cohort per family and matching photo/model fingerprints. The plot uses managed `load_percent` and `rtt_ms` and local `local_latency_ms`. Managed load uses configured interpreters in place of historical nominal VM cores. Local load uses `100 * frequency_hz * processing_ms / 1000` per run with one interpreter. Plot grouped load bars with 100/200/300% references and log latency lines connected only within groups.

In the [edge example](../rework_kickoff.md#independent-development-runs) on node3 (20 cores, Ubuntu 22.04), the sender logged 1,500 images at 4.89 Hz from first to last send. The trimmed means were 150.82 ms round trip and 48.57 ms service, giving 24.28% estimated load. Both project CLIs returned the same values. The run did not establish cross-host clock agreement.

## Figure 6 latency and application allocation inputs

The 55 `r01-f06-lat{000,010,…,100}-cpu{050,100,200,400,800}.yaml` cases use a full-quota 9-vCPU/9-GiB controller and worker plus four half-quota 1-vCPU/1-GiB publishers, 22 vCPUs and 22 GiB in total. Pin CPUs by study choice. Pair worker CPU and GiB at 0.5, 1, 2, 4 or 8. The archive used `int(value * 1000)` MiB. Publishers have 1 CPU/1 GiB each. Expect 6,000 images per worker at 5 Hz per endpoint over 300 seconds.

Select a [generated input](#prepare-a-private-deployment) with zero delay for the unshaped case. Disable both emulation and netperf for that case. At positive delay, enable netperf and 4g with cloud–endpoint one-way delay in both directions, jitter one tenth of delay and 7.21 Mbit/s. Verify routing even without shaping.

Use `--figure6-dir /path/to/fresh/figure6` for `LatencyCPUVariation_development.pdf` and JSON provenance. Require all 55, one MQTT cohort, authenticated lock replay including topology, process count and assignments, and complete positive finite `rtt_ms`. Keep load and selected queue measurements. If selected queue data is missing, the CLI still writes the RTT plot and returns 2. Plot delay against log RTT for the paired budgets. CPU and memory vary together.

## Figure 7 prospective protocol

Use the twelve `r01-f07-knative-ep{1,2,4,8}-cpu{2,4,8}.yaml` inputs. The [Knative profile](../../configs/profiles/software/k8s-knative135.yaml) on both ordered cloud clusters and the licensed flower fixture replace archived OpenFaaS and ImageNet. Keep the endpoint runtime. Pin CPUs by study choice and enable 4g and netperf. For 2/4/8 worker vCPUs give the worker 2/4/8 GiB (one GiB per core for the paper’s one GB). Keep the corresponding controller at 2/4/8 vCPUs and 4/6/10 GiB. Verify the applied VM and function allocations separately.

Use one interpreter allocation per invocation, worker affinity and 1–5 replicas. The function uses 1 CPU/1 GiB. Queue-proxy requests 0.1 CPU/100 MiB and limits 1 CPU/256 MiB. Two replicas exceed the smallest worker’s CPU budget. Keep Ready, pending and terminating counts. Each publisher has 0.5 CPU/0.5 GiB and offers 150 requests at 5 Hz with one in flight. List one fresh complete deployment per case. This follows the historical driver enumeration without assuming wider repetition or numerical equivalence.

`read_knative_measurements(directory)` checks native streams, Docker identity, command, placement, limits, terminal success, empty stderr, participant coverage, Service Host header, common ingress and exact counts, rates and intervals. Trim each endpoint’s raw `http_round_trip_ms` and `service_ms` intervals before conversion and average endpoint means equally. Preserve `endpoint_achieved_hz_mean` separately from `controller_group_achieved_hz` across sequential starts.

```sh
PYTHONPATH=. python3 -B projects/fastcontinuum-2023/analysis.py selection.json report.json --figure7-dir /path/to/fresh/figure7
```

Require all twelve complete HTTP observations including `http_round_trip_ms` and one compatible cohort. `figure7.pdf` plots log2 endpoint counts against latency by worker size. `figure7-values.json` preserves source, input, run, protocol and evidence bindings. Check effective resources, directed links, the serving backend, image provenance and cleanup against each deployment separately.

In the [single-publisher example](../rework_kickoff.md#independent-development-runs) on node1 (20 cores, Ubuntu 22.04), the smallest controller and worker served 150/150 requests. All 13 replica observations showed one Ready replica, zero pending and zero terminating. With one request in flight the publisher achieved 1.92 Hz at a target of 5 Hz. The controller measured 1.77 Hz for the group. The trimmed means were 487.31 ms round trip and 63.42 ms service. This one deployment cannot establish a scaling trend.
