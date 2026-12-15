# Maintained cellular-network translation comparison

[Source directory](../../projects/cellular-network) · [Documentation index](../README.md)

This project supplies the selected R14 worked comparison inspired by Gleb Mishchenko's 2025 thesis, [Network Simulation for AI in the Digital Continuum](https://atlarge-research.com/pdfs/2025-gleb-network-simulation-bsc-thesis.pdf), workload W2. It compares one accepted standard-network invocation with one accepted Verizon LTE invocation using the maintained English-to-Dutch workload. This is the [nominated maintained slice](../reproduction_inventory.md#additional-nominated-workflows); the original model/tokenizer identity and wider thesis evaluation remain unproved.

[cases.json](../../projects/cellular-network/cases.json) separately binds the new runnable YAML/software file hashes and the historical accepted run, source, lock, source-archive, result, portable-replay and preservation identities. The standard invocation is `b980fdc0-e31c-4993-93b2-0948fa486293` on `7dbec27e9773b616d0105a625232036038e31bb8`; Verizon is `34e64c02-cdff-46c8-98d3-56a858299440` on `0897dbc689d3f8641e9637f54604b0185d89c3f3`. Those development observations do not certify a future checkout or silently become the locks of the new case files. Operator evidence locations stay outside Git.

Both cases use the same 53 stripped corpus lines once, one subscriber processing child, the matched published CPU/amd64 image pair and pinned `Helsinki-NLP/opus-mt-en-nl` revision `8aad73b34ff36c090e7fc8a2eb7e2e7cca235d31`. The published pacing calculation remains `int((float(frequency) / 10) * duration)`: `frequency: 1`, `duration: 530`, configured nominal 0.1 Hz. The selected duration is explicit maintained-baseline policy. The [fixture](../../modules/benchmarks/text_translation/fixture.py) and [image/model/corpus provenance](../applications/translation-provenance.md) retain release attribution, dependency locks, model terms and the unresolved corpus import/license limitation. Expected Dutch text is a locked-model consistency reference, with no translation-accuracy or original-thesis reproduction claim.

The topology is one Kubernetes controller, one cloud worker and one endpoint. Each cloud VM has two vCPUs, 4 GiB and positive per-vCPU quota 1.0; the endpoint has one vCPU, 2 GiB and quota 0.5. Application worker limits are 1 CPU/2 GiB and endpoint limits are 0.5 CPU/0.5 GiB. Both cases require pinning, fresh QEMU deployment and requested teardown. They differ only in the experiment network setting: standard disables emulation; Verizon uses `4g_us_verizon_mahimahi` with its pinned uplink/downlink traces. Synthetic netperf is disabled for both workload windows.

## Run the cases

The two canonical inputs are [r14-translation-standard.yaml](../../projects/cellular-network/r14-translation-standard.yaml) and [r14-translation-verizon-lte.yaml](../../projects/cellular-network/r14-translation-verizon-lte.yaml), with shared [software.yaml](../../projects/cellular-network/software.yaml). Supply the ordinary operator environment profile named `r14-local` in the [existing profile lookup](../configuration_reference.md). No repository fallback for that name is shipped. Select an exclusive fresh runtime root, explicitly allocated addresses, `cpu_pin: true`, `netperf: false`, `delete_on_exit: true`, no external physical owners and `guest_release: '20.04'` to match the observed Focal workload cohort. Keep the Ubuntu 22.04 physical-host baseline distinct. Use a fresh admitted runtime root for each arm and follow the existing [normal-user host admission and cleanup workflow](../smoke_runner_isolation.md); these commands can create guests and are not offline checks.

```bash
python3 continuum.py projects/cellular-network/r14-translation-standard.yaml --output-dir "$STANDARD_RESULTS"
python3 continuum.py projects/cellular-network/r14-translation-verizon-lte.yaml --output-dir "$VERIZON_RESULTS"
```

Before a new run, verify the resolved profile, matched image pins, requested resources and address ownership. Later runs have new source, lock and run identities and require their own review before updating the accepted catalog. The shipped catalog records the two reviewed observations only.

## Reproduce the worked comparison offline

Point `STANDARD_EVIDENCE` and `VERIZON_EVIDENCE` at the preserved evidence roots containing `native-result/`, `source.tar`, `portable-reextract.json` and the catalog-pinned preservation inventory. Their paths and machine-specific profile contents are not part of the public project. Use a new output directory:

```bash
PYTHONPATH=. python3 projects/cellular-network/analysis.py "$STANDARD_EVIDENCE" "$VERIZON_EVIDENCE" "$NEW_OUTPUT_DIRECTORY"
```

The analysis verifies the catalog identities and all preserved payload sizes/hashes, then calls the existing [portable translation re-extractor](../../modules/benchmarks/text_translation/runtime.py) unchanged. That reader validates native CRI/Docker logs, the frozen fixture, image identities, every ordered input/output/reply, exact counts and marginal timing reproduction. No model, container, network or guest operation runs. The analysis also requires equal expected/actual text artifacts and requested application resources across arms. It emits deterministic `comparison.json`, `comparison.csv` and a standalone `comparison.md` table; no operator path is written to them. JSON binds the new runnable file identities separately from the historical accepted observation identities. Preserve these generated outputs with the input receipts; generated local evidence stays outside Git.

For fresh runs on a frozen candidate, copy the existing `cases.json` into the operator's existing evidence location and replace only the two ordered cases' `accepted` blocks with explicit new observation pins. The field name preserves the catalog format; supplying pins creates no acceptance authority. Each block retains exactly `source_commit`, `run_id`, `lock_sha256`, `preservation_file` and `files`. Pin `source.tar`, `native-result/result.json`, `native-result/experiment_lock.json`, `portable-reextract.json` and the named preservation inventory. Both runs must have distinct canonical UUIDs and the same explicit forty-hex source commit. Record and review the SHA-256 of the exact external catalog bytes. Keep every other catalog field, including runnable hashes, ordered case IDs and policy, identical to the tracked catalog; no post-freeze Git edit is needed.

```bash
PYTHONPATH=. python3 projects/cellular-network/analysis.py "$STANDARD_EVIDENCE" "$VERIZON_EVIDENCE" "$NEW_OUTPUT_DIRECTORY" \
  --catalog "$CANDIDATE_CATALOG" --catalog-sha256 "$CATALOG_SHA256"
```

The paired optional arguments select fresh observations; omitting both retains the original development-reference report byte-for-byte. External selections are bounded strict JSON and may change observation pins only. Candidate locks are revalidated with the normal public lock reader and compared with canonical project intent through the public in-memory resolver. Only operator base paths, allocated IP settings and configuration source context may differ; fixed topology, placement, Focal cohort, resources, workload/software pins, demand and network policy remain required. The result's resolved workload settings must also match its lock. The bounded uncompressed source archive's global Git PAX comment must match the supplied source commit. That checks claim consistency, not archive authenticity, complete source equivalence or a clean checkout; configuration locks likewise do not attest a framework Git revision. Final clean live-checkout/archive qualification and release approval remain operator preconditions. Optional reports record `selection_sha256` without its filesystem path. The committed reference catalog and old reports remain unchanged.

The accepted observations produce this table. Every displayed raw mean uses 53 finite samples; display rounds to six decimal milliseconds and the JSON/CSV retain the original numeric values. Each arm has 265 marginal timing rows and complete ordered output agreement.

| Case | Sent/processed/received | Processing mean (ms) | RTT mean (ms) | Preparation mean (ms) | Negative one-way exclusions |
| --- | --- | ---: | ---: | ---: | ---: |
| r14-translation-standard | 53/53/53 | 2932.156076 | 4219.721600 | 0.449905 | 28 |
| r14-translation-verizon-lte | 53/53/53 | 2956.872597 | 4333.131364 | 0.266885 | 0 |

Processing is the existing subscriber wall interval; RTT is publisher source-stamp-to-reply; preparation is the existing publisher loop-start-through-publish interval. These are separate marginal means, not an end-to-end decomposition. There is one observed invocation per arm, so no run-to-run variation, statistical significance or causal network-effect estimate is supplied. Twenty-eight versus zero excluded negative one-way points does not establish improved clock synchronization or one-way accuracy. Queue timing remains unobserved and `marginal_records_complete` remains false. Focal application kernel observations are explicitly unsupported; native VM XML/affinity/bandwidth evidence supplies discrete configuration checkpoints rather than continuous resource enforcement. The unmodified MQTT protocol supplies no unique-message guarantee.

## Replay and release boundaries

The Verizon workload has accepted counts, outputs, ordinary replay startup/final routing checks and owned cleanup. The [separate replay contract and platform case matrix](../reproduction_inventory.md#cellular-trace-replay) still owns `platform-replay-{verizon-lte,verizon-evdo,kpn-lte,kpn-5g-clear,kpn-5g-obstructed,custom}`. The catalog labels Verizon's workload observation separately; the other presets and supplied pair are not demonstrated by these two translation runs. Cloud/edge paths, independently selected core delays, once-per-direction traversal, management bypass, setup-failure cleanup and ordinary netperf retain their own evidence/status. Link their actual qualification records from the [maintained handoff](../rework_release_handoff.md); this comparison does not promote or waive them.

The wider thesis experiment matrix, original numerical equivalence, translation accuracy, calibrated one-way timing, scientific evaluation, rights/publication and final frozen-source release acceptance remain separate. Run focused offline tests with `PYTHONPATH=. python3 -m unittest tests.unit.test_cellular_network_analysis tests.unit.test_scoped_text_translation`.
