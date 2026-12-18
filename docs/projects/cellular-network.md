# R14 cellular-network translation comparison

[Source and case catalog](../../projects/cellular-network/cases.json) · [Study contract](../development/reproduction_inventory.md#additional-nominated-workflows) · [Workload and fixture](../applications/text_translation.md)

Compare the same English-to-Dutch workload on standard and Verizon LTE networks. This adapts W2 from Gleb Mishchenko’s 2025 thesis [Network Simulation for AI in the Digital Continuum](https://atlarge-research.com/pdfs/2025-gleb-network-simulation-bsc-thesis.pdf). The original model and tokenizer remain unverified. Each arm uses the full 53-message fixture once, one processing child and the same published CPU/amd64 image pair. Preserve the maintained `frequency: 1` and `duration: 530` for nominal 0.1 Hz.

## Run the cases

Use the [standard](../../projects/cellular-network/r14-translation-standard.yaml) and [Verizon LTE](../../projects/cellular-network/r14-translation-verizon-lte.yaml) cases with [shared software](../../projects/cellular-network/software.yaml). Only the network setting changes. Standard disables emulation. Verizon selects `4g_us_verizon_mahimahi` with pinned traces. Verify the following before each [admitted live run](../guides/smoke_runner_isolation.md).

- Supply `~/.continuum/configs/profiles/environment/r14-local.yaml` and check [profile resolution](../guides/configuration_reference.md#file-model). Allocate a fresh exclusive runtime root, addresses and result directory per arm. Use one Ubuntu 22.04 physical host, no external owners, `guest_release: '20.04'` (Focal), `cpu_pin: true`, `netperf: false` and `delete_on_exit: true`.
- Match the controller and worker at two vCPUs, 4 GiB and per-vCPU quota 1.0 each. The endpoint gets one vCPU, 2 GiB and quota 0.5. Worker and endpoint applications request 1 CPU/2 GiB and 0.5 CPU/0.5 GiB respectively. Verify the image pins and the actual path and teardown on each run.

```bash
python3 continuum.py projects/cellular-network/r14-translation-standard.yaml --output-dir "$STANDARD_RESULTS"
python3 continuum.py projects/cellular-network/r14-translation-verizon-lte.yaml --output-dir "$VERIZON_RESULTS"
```

## Reproduce the worked comparison offline

The tracked catalog binds runnable file hashes separately from historical observations. Under [SCOPE](../development/rework_release_handoff.md#networking-and-translation) `translation-inputs-en-nl-8aad73b-r1/` set `STANDARD_EVIDENCE` to `standard-7dbec27-53/` and `VERIZON_EVIDENCE` to `verizon-0897dbc-53/`, or supply intact portable copies. Choose a new output directory.

```bash
PYTHONPATH=. python3 projects/cellular-network/analysis.py "$STANDARD_EVIDENCE" "$VERIZON_EVIDENCE" "$NEW_OUTPUT_DIRECTORY"
```

The [analysis](../../projects/cellular-network/analysis.py) checks catalog and preservation hashes, then [re-extracts](../../modules/benchmarks/text_translation/runtime.py) native CRI/Docker logs, fixture, images, ordered inputs, outputs, replies, counts and timing. It requires equal expected and actual text artifacts and requested resources across arms. No model or deployment runs. Preserve `comparison.json`, `comparison.csv` and `comparison.md` privately. The worked pair yields `comparison.json` SHA-256 `f9c4564aee01747979336cd00a1fb73ba5c474f22af99ecbe302a1c0b119bf0c`. At `f176978` the digest was `eea4ff58f857fc2f951090e4f9c831d340e8564811cf095679eeb80667ab1dbc`. Only the embedded `replay_matrix.contract` guide path changed. The CSV and Markdown table are byte-identical.

| Case | Sent/processed/received | Processing mean (ms) | RTT mean (ms) | Preparation mean (ms) | Negative one-way exclusions |
| --- | --- | ---: | ---: | ---: | ---: |
| r14-translation-standard | 53/53/53 | 2932.156076 | 4219.721600 | 0.449905 | 28 |
| r14-translation-verizon-lte | 53/53/53 | 2956.872597 | 4333.131364 | 0.266885 | 0 |

Each arm has one invocation, 265 marginal rows, full ordered agreement and 53 finite samples per displayed mean. JSON/CSV preserve unrounded values. Processing uses the subscriber wall interval, RTT runs from publisher source stamp to reply, and preparation from publisher loop start through publish. These intervals can overlap. Queue timing is missing, `marginal_records_complete` is false and MQTT supplies no unique-message guarantee. Negative exclusions cannot establish clock improvement. Focal kernel metrics are unsupported. XML, affinity and bandwidth samples establish discrete checkpoints only. Avoid inferences about causality, run-to-run variation or translation quality.

## Fresh candidate pair

Copy the [current catalog](../../projects/cellular-network/cases.json) outside Git. Older copies embed the previous guide path and fail the policy check. Keep order, policy and runnable hashes unchanged. Replace only each `accepted` block. Give distinct canonical UUIDs for `run_id` and the **same** forty-hex `source_commit` for both. Supply `lock_sha256`, `preservation_file` and `files` with SHA-256 pins for the named inventory, `source.tar`, `native-result/result.json`, `native-result/experiment_lock.json` and `portable-reextract.json`. Independently review and hash this strict JSON file (≤1 MiB). Use both options together with fresh evidence and output paths.

```bash
PYTHONPATH=. python3 projects/cellular-network/analysis.py "$STANDARD_EVIDENCE" "$VERIZON_EVIDENCE" "$NEW_OUTPUT_DIRECTORY" \
  --catalog "$CANDIDATE_CATALOG" --catalog-sha256 "$CATALOG_SHA256"
```

The reader checks the public lock against resolved project intent, workload settings against that lock and the uncompressed Git archive’s global PAX comment against the commit. Only base paths, allocated IP settings and configuration source context may vary. `selection_sha256` records the chosen catalog. Verify clean checkout, archive identity and acceptance independently. An `accepted` field confers no authority.

The [replay matrix](../development/reproduction_inventory.md#cellular-trace-replay) separately requires Verizon LTE/EVDO, KPN LTE and both 5G presets, a custom pair, cloud/edge paths, core delays, traversal, management bypass, failure cleanup and ordinary netperf. The translation observation covers workload routing and cleanup on Verizon LTE only. Check both procedures offline with `PYTHONPATH=. python3 -m unittest tests.unit.project_cases.test_cellular_network_analysis tests.unit.test_scoped_text_translation`.
