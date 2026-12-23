# R02 CCGRID 2023

[Source and YAML](../../projects/ccgrid-2023) · [Paper](https://atlarge-research.com/pdfs/2023-ccgrid-refarch.pdf) · [Citation](README.md#citation) · [Study requirements](../development/reproduction_inventory.md) · [Development evidence and capacity](../development/rework_release_handoff.md#fast-and-ccgrid)

The [catalog](../../projects/ccgrid-2023/cases.json) binds the paper and 17 workflows to historical (`6879a42630a9f1d4ea6904c3236d93b5febb3e9f`) and maintained sources. Original images and numerical equivalence remain unresolved. The [reader](../../projects/ccgrid-2023/analysis.py) uses the [FAST selection, receipts, native verification and statistics](fastcontinuum-2023.md#run-the-offline-reader). Empty selection `{"schema_version": 2, "cases": {}}` reports 17 missing cases. The CLI returns 0 for a successfully rendered figure with complete observations for its cases. A report without a figure requires all 17 cases and a prepared Figure 8 model to return 0. Check missing or incomplete observations in the report on exit 2. Choose fresh paths, one render option per invocation, separate from the report.

```sh
PYTHONPATH=. python3 -B projects/ccgrid-2023/analysis.py selection.json report.json
PYTHONPATH=. python3 -B -m unittest tests.unit.project_cases.test_fastcontinuum_analysis tests.unit.project_cases.test_fastcontinuum_scaling \
    tests.unit.project_cases.test_ccgrid_analysis
```

Before collection, declare metrics, decisions and repetitions. Only Figure 6 has a recovered explicit repeat count. Use [private Jammy QEMU profiles, software and cached image pins](fastcontinuum-2023.md#prepare-a-private-deployment). Select stock Kubernetes for cloud, KubeEdge for edge and endpoint runtime on senders or all direct/local guests. Each endpoint sender or local container has 1 CPU/1 GiB. Use one application per worker, 5 Hz for 300 seconds, 1,500 nominal images per sender. VM memory in Figures 6 and 8 is a study choice of 1 GiB per vCPU. Verify effective VM quotas, container limits, interpreter counts and directed links independently, including with netperf disabled.

## Figure 6 deployment inputs

Use **three distinct complete deployments per case**. Allocate each deployment simultaneously. Disable both CPU pinning and netperf, use 4g and delete on exit. In the [selection](fastcontinuum-2023.md#selection-and-receipts), list all three result directories under the same case ID. The reader selects `rtt_ms` and `service_ms`, checks participants and image pins against each lock and permits different registry paths or ports across deployments.

| Input | [Archived source](https://github.com/atlarge-research/continuum/tree/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/configuration/experiment_large_deployments) | Selected deployment |
| --- | --- | --- |
| [r02-f06-cloud](../../projects/ccgrid-2023/r02-f06-cloud.yaml) | `cloud.cfg` | Eleven 4-vCPU cloud VMs at full quota, comprising one controller and ten workers. Forty 1-vCPU endpoints at quota 0.5. |
| [r02-f06-edge-large](../../projects/ccgrid-2023/r02-f06-edge-large.yaml) | `edge_large.cfg` | One 4-vCPU controller and ten 4-vCPU edge workers at full quota. Forty 1-vCPU endpoints at quota 0.5. |
| [r02-f06-edge-small](../../projects/ccgrid-2023/r02-f06-edge-small.yaml) | `edge_small.cfg` | One 4-vCPU full-quota controller, ten 2-vCPU edge workers at quota 0.75 and twenty 1-vCPU endpoints at quota 0.5. |
| [r02-f06-mist](../../projects/ccgrid-2023/r02-f06-mist.yaml) | `mist.cfg` | Ten direct 2-vCPU endpoint workers and ten 1-vCPU endpoint senders, all at quota 0.5, paired one to one without a resource manager. |

| Case | Nominal vCPUs | Guests | Base addresses on four / three hosts | Directed policies | Application CPU, memory, processes per worker |
| --- | ---: | ---: | ---: | ---: | --- |
| Cloud | 84 | 51 | 8 / 6 | 990 | 3.5, 3,500 MiB, 3 |
| Edge-large | 84 | 51 | 9 / 7 | 990 | 3.5, 3,500 MiB, 3 |
| Edge-small | 44 | 31 | 9 / 7 | 550 | 1.5, 1,500 MiB, 1 |
| Mist | 30 | 20 | 4 / 3 | 20 | 1.5, 1.5 GiB, 2 |

With four 20-core owners in the same order, the unpinned QEMU planner assigns 12, 12, 12 and 15 guests for both 51-guest cases. Each host supplies 21 GiB and 21 nominal vCPUs. The CPU quotas total 16.5, 16.5, 16.5 and 14.5 core equivalents respectively. Three such owners fall short of the 64 required even before overhead. Keep hardware and placement comparable across runs. Allow for SSH and policy setup, sample size and host overhead. Recheck [capacity and address allocation](../guides/smoke_runner_isolation.md#canonical-multi-host-admission) before launch.

Group publishers contiguously by VM order, four per cloud or edge-large worker and two per edge-small worker. That gives 6,000 or 3,000 nominal images per worker. Edge-large overrides edge–endpoint links to 30 ±5 ms at 7.21 Mbit/s. Cloud and edge-small keep the preset.

For Mist apply Table III, despite the paper prose and archived edge workers at quota 0.75. Pair processing VMs 1–10 explicitly with senders 11–20, 1,500 images per pair. Use 7.5 ±2.5 ms at 7.21 Mbit/s in both directions. Check the 1.5-CPU Docker limit separately from the VM’s one CPU-equivalent quota.

```sh
python3 continuum.py /path/to/private/r02-f06-edge-small.yaml --output-dir /path/to/private/ccgrid-deployment-results
PYTHONPATH=. python3 -B projects/ccgrid-2023/analysis.py selection.json report.json --figure6-dir /path/to/fresh/breakdown
```

`figure6.pdf` and `figure6-values.json` report mean and population standard deviation across three runs per shape. Weight components equally within a run. Compute communication as the signed difference between that run’s mean RTT and service time, including queueing and reply overhead. The retained driver used independent minima and subtracted preparation. In the current workload preparation overlaps RTT, so subtracting it in full would misstate the residual. This estimate cannot isolate network transit.

## Figure 7 endpoint scaling inputs

Use the [FAST Figure 5 mapping and renderer](fastcontinuum-2023.md#figure-5-endpoint-scaling-inputs). Keep the `r01-f05-*` experiment identity in the lock and the corresponding `r02-f07-*` identity in `cases`. Retain all nine cases from the [main driver](https://github.com/atlarge-research/continuum/blob/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/scripts/replicate_paper.py#L157-L159). Only the [smaller GCP driver](https://github.com/atlarge-research/continuum/blob/269e64834c93883127afc071a21220066ed4c445/scripts/replicate_paper.py#L141-L143) omitted the two eight-publisher cases. Enable pinning and 4g, with netperf off for local only. Share runs between studies only when source, protocol, repetitions, timing definitions, images, data, effective settings and links match. Within each report require distinct run IDs.

```sh
python3 continuum.py /path/to/private/r01-f05-edge-ep2.yaml --output-dir /path/to/private/ccgrid-results
PYTHONPATH=. python3 -B projects/ccgrid-2023/analysis.py selection.json report.json --endpoint-scaling-dir /path/to/fresh/scaling
```

## Figure 8 model inputs

Keep loaded observations A (local) and B (edge with two senders) separate from their full-quota normalization runs. Pin CPUs and disable netperf. B overrides the Figure 7 edge–endpoint preset of 7.21 Mbit/s with 8 Mbit/s. Use distinct measurements. Local and loaded offload use one interpreter each. Offload normalization uses three. The [retained development figure](../development/rework_release_handoff.md#fast-and-ccgrid) used one repetition per input. Verify the effective policy, coefficients and backend. Figure 8 uses no one-way timing.

| Input | [Archived source](https://github.com/atlarge-research/continuum/tree/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/configuration/model) | Selected VM and workload policy |
| --- | --- | --- |
| [r02-f08-local](../../projects/ccgrid-2023/r02-f08-local.yaml) | `local.cfg` | One 1-vCPU endpoint at quota 0.5. Combined container uses 1 CPU/1 GiB. Emulation is off. |
| [r02-f08-local-normalize](../../projects/ccgrid-2023/r02-f08-local-normalize.yaml) | `local_normalize.cfg` | One 1-vCPU endpoint at full quota. Combined container uses 1 CPU/1 GiB. Emulation is off. |
| [r02-f08-offload](../../projects/ccgrid-2023/r02-f08-offload.yaml) | `offload.cfg` | One 4-vCPU full-quota controller, one 2-vCPU edge worker at quota 0.75 and two 1-vCPU endpoints at quota 0.5. Worker uses 1.5 CPUs/1,500 MiB. 4g limits edge–endpoint throughput to 8 decimal Mbps. |
| [r02-f08-offload-normalize](../../projects/ccgrid-2023/r02-f08-offload-normalize.yaml) | `offload_normalize.cfg` | One 4-vCPU controller, one 4-vCPU edge worker and one 1-vCPU endpoint, all full quota. Worker uses 3.5 CPUs/3,500 MiB. Emulation is off. |

```sh
python3 continuum.py /path/to/private/r02-f08-offload.yaml --output-dir /path/to/private/ccgrid-model-results
PYTHONPATH=. python3 -B projects/ccgrid-2023/analysis.py selection.json report.json --figure8-dir /path/to/fresh/figure8
```

Select all four inputs with `combined`, `publisher` and `subscriber` receipts. Inspect `figure8_preparation` in the report. Require complete metrics, agreement with each authenticated lock and equal photo/model fingerprints across combined and MQTT producers. Keep program and image identities distinct. Mismatches leave reasons and no coordinates.

| Input | Required metrics | Use |
| --- | --- | --- |
| Local A | `local_processing_ms`, `local_latency_ms` | Loaded observations |
| Local normalization | `local_processing_ms` | Local processing seconds |
| Offload B | `service_ms`, `preparation_ms`, `rtt_ms` | Loaded observations |
| Offload normalization | `service_ms`, `preparation_ms`, `payload_bytes` | Worker service seconds, publisher preparation wall seconds and mean bytes |

Apply the normalization coefficients directly to loaded capacities without a core or interpreter multiplier. In the following calls `Tproc` and `Tpre` are seconds, `R` is Hz per sender, `E` is sender count, `Ce` and `Co` are endpoint and worker cores and `Qe` and `Qo` are quota fractions.

- `local_constraints(Tproc, R, Ce, Qe)` checks `Tproc * R <= Ce * Qe`.
- `offload_constraints(Tproc, Tpre, R, E, Co, Qo, Ce, Qe, D, B)` requires `Tproc * R * E <= Co * Qo`, `Tpre * R <= Ce * Qe` and `D <= B`. The caller supplies demand. The study uses `D = mean_payload_bytes * 8 * R / 1e6` per publisher and `B = 8` decimal Mbit/s. Include the 35-byte trailer. MQTT/IP overhead requires an independent observation.

Each constraint records demand, capacity, unit, signed headroom (capacity minus demand) and inclusive pass. All must pass. Preserve negative headroom without clipping or tolerance. Reject nonfinite inputs and derived overflow. Equality passes the paper’s equations even though the retained script uses strict inequality.

`figure8.png` uses equal scales with capacity on x, demand on y and a true `y=x` boundary. Mark A and B in black. The historical preference rule colors demand at or above capacity red, including viable equality. Otherwise demand up to 0.5 is yellow, up to 2 blue and higher green. Retain `figure8-values.json` with source/run/protocol/producer bindings, measured observations, coefficients, all constraints and remaining limitations.
