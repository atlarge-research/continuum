# R03 Columbo control-plane trace

[Source](../../projects/columbo) · [Case and timing definitions](../../projects/columbo/cases.json) · [Required scope](../development/reproduction_inventory.md#br23-projects-and-case-manifest) · [Strict development results](../development/rework_release_handoff.md#columbo-and-kata)

Reproduce the [archived `call_1`](https://github.com/atlarge-research/continuum/blob/1f1980e1e0b4d5828059f646d768edaaaa611525/configuration/experiment_control/microbenchmark/qemu/deployment/call_1.cfg) slice of *Columbo: A Reasoning Framework for Kubernetes' Configuration Space* (ICPE 2025). The strict pilot captured six bounded current events. The clean candidate still needs a fresh proof. Wider sweeps remain outside this case.

## Normal CLI trace collection

The [experiment](../../configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml) selects [`empty`](../../modules/benchmarks/empty/descriptor.py) and KubeControl on two full-quota cloud guests of eight pinned vCPUs and 32 GiB each. Use the recovered Alpine shell image pinned in the experiment. The [Python recipe](../../application/empty/src) produces different bytes.

1. Complete [host admission](../guides/smoke_runner_isolation.md) with capacity for 16 vCPUs and 64 GiB plus base and host overhead. Under `~/.continuum/configs/profiles/` prepare `environment/columbo-r03-local.yaml` from [local QEMU](../../configs/profiles/environment/local-qemu-cpupin.yaml). Select `guest_release: "22.04"`, `cpu_pin: true`, `netperf: false` and `delete_on_exit: true` with private root, bridge, placement and addresses. Keep emulation disabled.
2. Prepare `software/columbo-r03-local.yaml` from [the template](../../configs/profiles/software/kubecontrol.yaml). Preserve cloud assignment, `kube_version: v1.27.0`, `kube_deployment: call` and `cache_worker: true`. Add the [R03 node and image pins](columbo_on_continuum.md#explicit-software-inputs). [Profile lookup](../guides/configuration_reference.md#file-model) takes the first match without merging. Keep the two identically named files in separate profile directories. A single file beside the experiment would shadow both. Verify the selected paths and hashes in the resolved lock.
3. From an admitted checkout with an empty eligible cache, run all three phases. The [collector](../../modules/benchmarks/empty/runtime.py) verifies the pre-pulled immutable image, then submits one scheduler-managed Job with worker affinity, `imagePullPolicy: Never`, `50m` CPU and `500Mi` requests, no limits, no retries and a 180-second Job deadline. The workload sleeps 30 seconds after its marker.

```sh
python3 continuum.py configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml --output-dir /absolute/private/columbo-results
```

Check `CLOUD OUTPUT`, `result.json`, `benchmark/manifest.json`, `benchmark/proof.json`, `benchmark/annotated.json` and `benchmark/timings.csv` against raw command, CRI and journal bytes. Verify all six finite offsets, their uncertainty, current Job, Pod, Node, boot, container and process identities, UID-preconditioned cleanup and deployment teardown. Preserve partial evidence on failure.

## Explicit offline analysis

Use the canonical absolute path to the invocation’s benchmark manifest and its independently retained SHA-256 from the authenticated artifact inventory. The [project CLI](../../projects/columbo/analysis.py) calls the [empty benchmark reader](../../modules/benchmarks/empty/analysis.py) and emits JSON and exits 0 for internal completeness or 1 for a hold. Malformed or unpinned manifests can fail before output. `qualified` stays false. Review source, native identity, clock discipline and receipt authenticity separately.

```sh
python3 projects/columbo/analysis.py --manifest /absolute/private/invocation/benchmark/manifest.json --sha256 "$MANIFEST_SHA256"
```

### Follow the selected attempt

- Use schema 1 with `case: r03-call-1`, nonempty `run_id`, exact 40-character `source_commit`, `proof` and `files`. Each pin has contained canonical relative `path`, `bytes` and `sha256` with no links. Raw rows also bind component, Node UID, boot, clock, source hash, process PID and identity hash. Use `instrumentation_protocol: r03-correlated-v1` and repeat `instrumentation_patch_sha256` in the proof.
- Require the same schema and commit, component `source_artifacts`, `processes` keyed by path, `current` namespace, Job/Pod names and UIDs, owner Job UID, immutable container ID and decimal process-local creation `attempt_id`. Match the application process to that container. `creation` must prove success and returned UID. Each association pins raw file, one-based line, line digest, marker, complete current identity, Node, boot and source.
- Match `current_cri` to the actual Pod UID, runtime-prefixed container ID, container name, raw sandbox ID, uint32 container and sandbox attempts and both inspection hashes. Require container attempt zero. Check successful creation, queue and terminal records using the exact process-local creation, queue and sync IDs and container name. Preserve distinct attempts as auxiliary observations. Missing, ambiguous, failed or duplicate results on the selected chain hold, including a conflicting second claim on the same container.
- Follow `0028` → `0277` → `0124` → `0500` → `0514` → application. `0277` precedes validation and creation and has no Pod UID. `0514` follows sandbox handling and configuration and precedes container creation. Match the actual sandbox at that point through terminal result, allowing a prior replacement. Never invent future container fields or infer a new sandbox. A postStart failure cannot prove success. An application print alone proves neither readiness nor completion. Names, anonymous API markers and temporal proximity cannot repair a missing association.

### Clock and size checks

For `r03-causal-envelope-v1` verify two pinned SSH observers, `clock_files`, `clock_start` log and read receipts and the apply `origin`. Bracket guest realtime with owner monotonic readings. Require clock-step watches from submission through confirmation of the first current CRI Start. Require strict raw order within one watched clock and disjoint ordered envelopes across clocks. Preserve raw nanoseconds, timezone, signed deltas and elapsed bounds. The nominal offset is an interval midpoint. Two distinct same-clock events can share a midpoint. Missing coverage, steps or overlap hold strict timing.

Historical offset proofs instead require Node, boot, offset, nonnegative uncertainty, inclusive clock window and proof SHA for each domain. Check all events inside their windows with nonnegative elapsed values and ordered intervals. Never repair a negative delta by adding an hour or assume stability between observations.

Allow at most 16 pinned files including proof and clock inputs, 32 MiB aggregate including manifest and read reservations, 1 MiB each for manifest and proof, 4 MiB per causal clock or Start file, 64 KiB per line and 100,000 lines or events. Annotation overflow at 4 MiB omits events and holds completion. Retain originals. The 180-second wall and 120-second process CPU checks around output cannot interrupt a blocked system call.

## Correlated instrumentation derivative

Use recovered Kubernetes source `1b4ffff113e941f5197a7161b86e04f85ce40795` and [R03 patch](../../projects/columbo/instrumentation/r03-correlated-v1.patch) SHA-256 `142f104fbc21710a7cab6be3411fb66113e52fa730fbb4db112b9558bceeca1c`. Verify all 13 paths, zero-fuzz GNU patch application and resulting hashes. An intermediate representation passed a custom check but failed at an import hunk. Preserve the existing observation points and adjacent `[CONTINUUM-R03-CORRELATED-v1]` records. The Go 1.20.3 candidate passed five packages, seven selected tests and nine builds totaling 586,260,480 bytes. [SCOPE](../development/rework_release_handoff.md) `colart-r03-source-work-732b5f38db9648c6/` binds audit `6e4cf3aa…` and acceptance `6b6fc8b1…`. Full Kubernetes testing and independent compiler reproducibility remain separate.

### R04 correlated successor

Apply the [33,336-byte successor](../../projects/columbo/instrumentation/r04-correlated-v1.patch) after R03. Its SHA-256 is `bc36a71cd539ce07e1e6622d1d4e78c1427940355c35d6c49c1ce591594b2bc1`. It adds seven producers including API priority and fairness. Bind `0401` to the measured Job create, command, request, PID, response UID and resource version. Keep `v1.27.0-16+1b4ffff113e941.r04corr1` distinct. See [R04 timing and CSV limits](kube_kata_on_continuum.md#r04-csv-qualification).

## Portable artifact preparation

The [project packager](../../projects/columbo/artifacts.py) accepts explicit canonical source and output locations. It shares the [archive verifier](../../modules/software/kubecontrol/archive.py) with KubeControl, which checks the pinned manifest and compressed node archive before installation. Obtain admitted receipts and pins independently. Share one `Budget` across operations in one allocation. It charges failures and checks 600 seconds wall including a 30-second reserve, 180 seconds process CPU, 4 GiB logical reads, 2 GiB decoded, 2 GiB writes and 64 MiB proof. Verify space and headroom separately. Preserve failures and use fresh output directories.

1. `load_candidate(audit_path, audit_sha256, acceptance_path, acceptance_sha256, budget)` verifies externally pinned source receipts.
2. `prepare_node_archive(candidate, source_root, output, budget)` packs six binaries in `kubernetes/node/bin/`, complete patched source including hidden files in `kubernetes/kubernetes-src.tar.gz` and notices in `kubernetes/LICENSES/`. Verify the 529 source files, 383 directories and 29 Go notice files. Recheck sorted members, epoch, ownership, modes, links, bounded PAX records, gzip framing and CRC. A second serialization must reproduce the hash.
3. `prepare_image_contexts(candidate, source_root, base_inputs, output, budget)` binds runner, proxy and setcap repositories to exact Linux/AMD64 leaves, configs and proof identities. Use separately admitted builds for the four [instrumented roles](columbo_on_continuum.md#provenance-and-retrieval). Verify context readback, OCI graph, ordered DiffIDs, actual binaries, notices and apiserver `cap_net_bind_service=+ep`. Preserving that xattr leaves live capability use to verify. Packing and acquisition convey no redistribution rights.
