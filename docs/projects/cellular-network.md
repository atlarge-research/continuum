# R14 cellular-network translation comparison

[Source and case catalog](../../projects/cellular-network/cases.json) · [Study contract](../development/reproduction_inventory.md#additional-nominated-workflows) · [Workload and fixture](../applications/text_translation.md)

Compare the same English-to-Dutch workload on standard and Verizon LTE networks. This adapts W2 from Gleb Mishchenko’s 2025 thesis [Network Simulation for AI in the Digital Continuum](https://atlarge-research.com/pdfs/2025-gleb-network-simulation-bsc-thesis.pdf). The original model and tokenizer remain unverified. Each arm uses the full 53-message fixture once, one processing child and the same published CPU/amd64 image pair. Preserve the maintained `frequency: 1` and `duration: 530` for nominal 0.1 Hz.

## Run the cases

Use the [standard](../../projects/cellular-network/r14-translation-standard.yaml) and [Verizon LTE](../../projects/cellular-network/r14-translation-verizon-lte.yaml) cases with [shared software](../../projects/cellular-network/software.yaml). Only the network setting changes. Standard disables emulation. Verizon selects `4g_us_verizon_mahimahi` with pinned traces. Verify the following before each [admitted live run](../guides/smoke_runner_isolation.md).

- Run both cases on the same Ubuntu 22.04 host and source revision. Supply the [QEMU environment](../guides/configuration_reference.md#configure-the-qemu-environment) at `~/.continuum/configs/profiles/environment/r14-local.yaml`. Set the four tool paths, bridge, gateway and registry port. Allocate a fresh exclusive runtime root, addresses and result directory per arm. Use no external owners, `guest_release: '20.04'` (Focal), `cpu_pin: true`, `netperf: false` and `delete_on_exit: true`.
- Match the controller and worker at two vCPUs, 4 GiB and per-vCPU quota 1.0 each. The endpoint gets one vCPU, 2 GiB and quota 0.5. Worker and endpoint applications request 1 CPU/2 GiB and 0.5 CPU/0.5 GiB respectively. Verify the image pins and the actual path and teardown on each run.

```bash
python3 continuum.py projects/cellular-network/r14-translation-standard.yaml --output-dir "$STANDARD_RESULTS"
# After checking teardown, update the local allocation for the second run.
python3 continuum.py projects/cellular-network/r14-translation-verizon-lte.yaml --output-dir "$VERIZON_RESULTS"
```

## Compare your runs

Set `STANDARD_RUN` and `VERIZON_RUN` to the directories containing the two printed `result.json` files. Keep each invocation directory intact. Choose a new output directory under a trusted private parent. The reader creates it with owner-only access.

```bash
PYTHONPATH=. python3 projects/cellular-network/analysis.py --runs "$STANDARD_RUN" "$VERIZON_RUN" "$NEW_OUTPUT_DIRECTORY"
```

Open `comparison.md` for the table and `comparison.csv` or `comparison.json` for unrounded measurements and run identities. The [reader](../../projects/cellular-network/analysis.py) checks the selected locks, matched physical host, resources, ordered texts, image identities, timing samples and teardown. It also checks the recorded Verizon preset and replay completion and cleanup. It omits local paths and machine IDs. No separate catalog or source archive is needed for analysis.

Keep the revision and hardware description alongside the results. At [release acceptance](../development/rework_milestone_release_plan.md#5-exact-candidate-acceptance), independently verify both runs against the same clean candidate and inspect the actual routes, traces, traffic and cleanup. The report alone cannot establish source revision or packet traversal.

## Reproduce the worked comparison offline

The tracked catalog binds runnable file hashes separately from historical observations. Under [SCOPE](../development/rework_release_handoff.md#networking-and-translation) `translation-inputs-en-nl-8aad73b-r1/` set `STANDARD_EVIDENCE` to `standard-7dbec27-53/` and `VERIZON_EVIDENCE` to `verizon-0897dbc-53/`, or supply intact portable copies. Choose a new output directory.

```bash
PYTHONPATH=. python3 projects/cellular-network/analysis.py "$STANDARD_EVIDENCE" "$VERIZON_EVIDENCE" "$NEW_OUTPUT_DIRECTORY"
```

This example uses the two preserved development runs on node2 (Xeon Silver 4210R, Ubuntu 22.04) at `7dbec27` and `0897dbc`. These predate the current host receipt. The reader verifies their preservation hashes before [re-extracting native results](../../modules/benchmarks/text_translation/runtime.py). The archived comparison yields `comparison.json` SHA-256 `f9c4564aee01747979336cd00a1fb73ba5c474f22af99ecbe302a1c0b119bf0c`.

| Case | Sent/processed/received | Processing mean (ms) | RTT mean (ms) | Preparation mean (ms) | Negative one-way exclusions |
| --- | --- | ---: | ---: | ---: | ---: |
| r14-translation-standard | 53/53/53 | 2932.156076 | 4219.721600 | 0.449905 | 28 |
| r14-translation-verizon-lte | 53/53/53 | 2956.872597 | 4333.131364 | 0.266885 | 0 |

Each arm has one invocation, 265 marginal rows, full ordered agreement and 53 finite samples per displayed mean. JSON/CSV preserve unrounded values. Processing uses the subscriber wall interval, RTT runs from publisher source stamp to reply, and preparation from publisher loop start through publish. These intervals can overlap. Queue timing is missing, `marginal_records_complete` is false and MQTT supplies no unique-message guarantee. Negative exclusions cannot establish clock improvement. Focal kernel metrics are unsupported. XML, affinity and bandwidth samples establish discrete checkpoints only. Avoid inferences about causality, run-to-run variation or translation quality.

The [replay matrix](../development/reproduction_inventory.md#cellular-trace-replay) separately requires Verizon LTE/EVDO, KPN LTE and both 5G presets, a custom pair, cloud/edge paths, core delays, traversal, management bypass, failure cleanup and ordinary netperf. The translation observation covers workload routing and cleanup on Verizon LTE only. Check both procedures offline with `PYTHONPATH=. python3 -m unittest tests.unit.project_cases.test_cellular_network_analysis tests.unit.test_scoped_text_translation`.
