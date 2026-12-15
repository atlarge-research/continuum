# Engineering decisions and evidence

Use the [plan](rework_kickoff.md) for what to do next, the [case manifest](reproduction_inventory.md) for what to measure and the [matrix](../docs/release_certification_matrix.md) for certification. These results explain constraints on future changes. They do not authorize a launch.

**Finding a receipt.** SCOPE means the private node4 directory `/mnt/sdc/matthijs/continuum-br23-scope-20261107.vD7drwN2`. Short source IDs refer to local Git commits. Staged tree IDs describe the bytes actually tested before commit. For original receipt names, full hashes, raw failure references and review limits use the immutable source below. Ranges in this document refer to that version. A fresh clone can guide implementation without private storage. Recover missing evidence before relying on its claims.

```sh
git show 8373ad2d64a2d7e4baf3bab9af162589f5d10fb3:docs/rework_release_handoff.md | sed -n '221,228p'
```

## WAMR400 startup hold

On node2, `f32c403` invocation `d7360263-2067-4e73-a158-59de7beb0704` exited one. Replay authenticated 1,098 portable pins, 221 initial attempt-zero bindings across 31 batches and **zero verified terminal completions**. Peak sampled Running was 265. Seeing 400 Pods across all phases proved neither readiness nor completion. Worker `command-0109` found Pod `a37faf77-a52d-4ba9-8b98-9ac9442d4250` Running in CRI at PID 39968. The following `/proc/39968/stat` read failed. Preserve the unknown terminal status and cause.

UID-scoped API and CRI absence and 663 same-boot process absences passed. The other 179 Pods lack original generation evidence. Guest cleanup stays held even though both guest UUIDs, nine seeds, guest pins and owned registry were retired and protected inventory and registry stayed unchanged. Retain stale neighbor observations and require fresh shared-network clearance. SCOPE `r12-wamr-startup400-admission-20261201.OPrsWnrj/native-evidence.tar` SHA-256 `8980cea17a14f8b39f7eb4cc7ae255316b3626311a296b2d7e7a3aa913d5719d`. Lines 221–228 bind the separate terminal and address receipts.

### What changed for the other engines

Compare [the collector](../modules/benchmarks/wasm_memory/runtime.py) with [native rejection tests](../tests/unit/test_wasm_startup_native.py). Grouping amortizes observations while applications are alive. At the checkpoint only crun/Wasmtime and runc/Python at 400 use the larger groups of up to 24. WAMR still uses at most eight. Preserve task census at the end of each group, executable, library, shim, sandbox, process-generation and runtime checks appropriate to the handler, initial Start frames, independent terminal reads and guarded deletion. CRI Running can precede a missing process. Never reconstruct native evidence from aggregate Job success.

Both successful node2 runs used two eight-vCPU, 100-GiB Jammy guests and stock Metrics Server. Both verified 400 native bindings, 400 completions in 50 terminal batches, 1,200 process generations absent, workload cleanup and deployment teardown. The later commits contain the changes. The runs used these staged trees (lines 5–37).

| Arm and resulting commit | Base and tested tree | Invocation and evidence under SCOPE | Peak sampled Running |
| --- | --- | --- | --- |
| crun/Wasmtime `2b234f4` | `125f5ee` + `3549abd36921570073b2338068a92a03624d100f` | `c532dc53-08ac-472b-afdc-5d2f406a6823`, `r12-wasmtime-startup400-digests-node2-20261215.ndnUbNWD/native-evidence.tar`, SHA-256 `e5fb3a3e9faf237707df5ba7938076d909613d40b80ffaaaf9721e6bec2e9926` | 386 |
| runc/Python `8373ad2` | `2b234f4` + `43154feaf508a6dcfe548cd5576251bd7a630460` | `87c01792-3897-41f0-bffa-295d67fa2221`, `r12-python-startup400-group-node2-20261215.quku8TA1/native-evidence.tar`, SHA-256 `e5ec00e670a95887fdd54d33a5a81a35e001ebe012f1ac161c9c7178316ba932` | 363 |

Wasmtime first lost an executable after 198 bindings. Grouping alone reached 291 but left missing and stopped tasks. Bounded file reuse plus grouping passed in 21 batches. Python’s three prior attempts remain held (lines 207–214). The success used 24 batches and separate configured runc readback. Inspect `readback/readback-terminal.json` and `readback/binding-timing.json` there. Owner and worker durations cannot be subtracted as if clocks were synchronized. Neither success establishes simultaneous occupancy, memory or submission-to-last-start latency.

The [coverage table](rework_kickoff.md#r12-coverage) combines these results with SCOPE `r12-cut-readiness-8b3de1d-20261201.A7qhNRVc/readiness-da07450.json` (SHA-256 `cde6ad81cdf81e74fd61629a960aeb67b8a82f0ac2cc5a53bdc6722bd2395ef7`). This index binds the catalog, YAMLs, prior attempts, source revisions and receipts. Both WasmEdge 100-Pod arms remain held. The crun ordering retry `956b549` lost PID 17409 at the mapped-library probe after 87 bindings. The shim attempt `10c4031` lost PID 14363 after 40. Both verified zero terminals and lack full cleanup generations (lines 85–89 and 179–185). Wasmer shim succeeded on `45502e9` after native checks moved ahead of log reads (`d348a98`, lines 187–192). Do not generalize that recovery across engines.

## R12 memory and figures

Startup and memory use different holds and resource declarations. Follow the [memory procedure](projects/wasm-memory.md#memory-windows-and-replay) for exact identities and window checks. A 110-slot worker and /24 cannot host 400 applications. Recheck actual capacity on a fresh 500-slot /22 cohort. Bind API, native runtime and worker samples during idle and loaded intervals. Discrete concurrent observations leave gaps. A private Metrics Server adds producer attribution, changes the input and still cannot prove every HTTP request or continuous coverage.

- **Python/runc.** The short window lost membership. A longer hold and two native passes enabled discrete checks. The first private 100-Pod run `bc42400` lacked repeated loaded points for 31 Pods. Keep it held even though the extended repeat `f927849` passed the discrete criterion. Lines 714–722, 758–849 and 501–516 bind the ten-, hundred- and 400-Pod captures.
- **WAMR.** Stock checkpoints on `00ee05e`, `910cc7e` and `33976d7` cover 10, 100 and 400. Private 400 adds producer evidence. Keep the same RuntimeClass UID and matched pause and application tasks across passes (lines 343–380). WasmEdge required actual worker metrics before baseline. Wasmtime exposed conflicting observations at one timestamp. Quarantine the whole conflicting group. The repeat on `d325fbd` yielded five qualifying provisional loaded pairs without curing the first run (lines 233–242 and 267–274).
- **Operands.** `125f5ee` preserved five default replays. The usable private tables had 102, 1,034 and 3,632 Python rows and 3,636 WAMR rows. The inadequate first hundred-Pod sample produced no table. Compare `r12-memory-operands-20261127.cAXq6cNG/operands.jsonl` and `r12-wamr400-memory-operands-20261130.Ecfrv3Qp/operands.jsonl` with lines 39–43.
- **Historical comparison.** Plot source `e2dc2ef1f0678703e1c1eb92076f15cf36a03f5d` reproduced 90 numeric inputs and panel order. Figure 10 excludes the three literal shim zeros at 400 from Kubernetes means. Preserve the zeros and missing-density interpretation separately. Original CSVs, repeat counts, raw units and normalization remain uncertain. SCOPE `r12-historical-figure-reference-20261201.j08thy6O/historical-figure-reference.json` and lines 169–172, 285–288 and 1090–1103 identify the references. Fresh figures need qualified new data.

## Columbo and Kata

**Instrumented Kubernetes.** Keep stock and instrumented artifacts separate. The [build guide](projects/columbo.md) binds recovered sources, patch, compiler, archive and images. A successful build alone cannot prove deployment. For static Pods distinguish the API mirror object and owning Node from the native CRI UID identified through the file mirror annotation. Keep kube-proxy on its API UID. Require current image, process, attempt and Pod identity across observations.

**R03.** The `95747df` run correctly withheld offsets without qualified clock observations. Strict `call_1` on `ca46e11`, node3 invocation `30cf23d6-4812-4fa3-ae49-36f1fe97e871`, replayed 210 artifacts and six finite bounded events with cleanup. See SCOPE `r03-strict-node3-20261127.Vqxx2Ii8/native-evidence.tar` and lines 744–749. The older Columbo pilot at lines 2001–2029 used a different source. Readiness or six populated fields alone cannot establish clock order. Retain raw deltas, signed bounds and nominal midpoints separately.

**R04.** Use the [clock and export readers](kube_kata_on_continuum.md#optional-resource-metrics-for-r04). Bracket each observation on the owner clock, detect realtime steps, bind guest boot and process generation and reject ambiguous cross-clock order. Jaeger process keys alone cannot identify the worker clock. On `07388f8` the API-to-kubelet edge spanned −1.415 to +12.452 ms. Four CSV holds remained despite 100 completions. `53d2f10` reproduced all four families. Offline shim replay `a4cf142` and paired resource refinement `00909f4` narrow intervals without manufacturing order. Lines 465–483 and 63–71 bind the original archives.

The 100 ms clock cadence in `d2e5a5b` leaves resource sampling at 45 seconds. Both node2 runs on base `00909f4` verified 100 completions, 100 shim witnesses, 400 local edges, dual owner enclosures for 500 operands and cleanup. SCOPE captures and replay hashes are bound at lines 45–61.

| Tested tree and SCOPE child | Reproduced | Time-bounded | Limit |
| --- | --- | --- | --- |
| `8ebc03388d06362c19c7ab7bd4a276b176a56742`, `r04-clock-100ms-node2-20261215.N79bt8nt` | 36/36 | 35/36 | Baseline CPU window began outside observation. Missing NodeMetrics and SSH timeout in attempt two. OS and Kubernetes exports held. |
| `acbc89b04e04f8d565ea955d10c41a1f1b00eb12`, `r04-clock-100ms-repeat-node2-20261215.G4fLEqr5` | 48/48 | 47/48 | Four exports (1,400 deployment, 800 Kata, 18 OS, 30 Kubernetes rows). Second API-server target-to-scrape order uncertain. Only 29 producer rows inside historical interval. |

The private dual-node Metrics Server and transport builds (lines 692–713) allow value replay. Preserve incomplete attempts and require independent proof for individual attribution, continuous coverage and global calibration. Denser observation alone did not settle these.

**R07.** Verify nested KVM, guest-owned devmapper and actual reboot recovery separately for QEMU and Firecracker. One-Pod and reboot pilots are at lines 886–917. The `adc0b52` runc CPU pilot bound eight measured Pods after warmup (lines 976–980). Reuse its end-to-end definition only with CPU coverage through completion.

Both bounded 1,000-Pod attempts on `49214b7` exited one. A stock 110-slot worker assigned 107 application and three system Pods. Later observation groups matched 893 Pending UIDs with “Too many pods” events. Setup warnings and sequential reads prevent a complete causal or historical capacity claim. Empty API lists hid 42/70 remaining CRI sandboxes and 1/12 exited containers respectively. Outer teardown passed. Keep guest cleanup held. Lines 311–314 and 483–494 locate both captures and event joins. Do not silently substitute the dense Wasm profile.

## Provisioning and teardown

- Always select `qemu:///system` for creation, inventory and destruction. The default URI let a successful operation hide surviving domains. `ad166bf` and the paused guest and benchmark reruns corrected that path. Keep failed teardown on `c9c9910` distinct from the repair (lines 1664–1687 and 1729–1736). The earlier `dd744c2` operational and remote proofs predate the current admission path (lines 1633–1661).
- On the ordinary CLI, [fresh admission](../infrastructure/qemu/qemu.py) refuses existing same-account reclaim candidates. Verify current owner and protected UUID inventory across all hosts. A private `0700` runtime ancestor blocked libvirt on node1. Use a dedicated traversable runtime and separate private output. Preserve SSH trust, actual roots and guest bindings on resume. A dropped worker lock does not prove a remote command stopped. Inspect before retrying. [Walkthrough](developer_walkthrough.md) · Lines 1030–1089.
- A checksum-pinned Kubernetes package download can fail at transport. `14c1101` added a verified CDN fallback. Accept recovered play failures only after checking actual rescue outcomes (`ea118fd`). Preserve original failures. `64bfd84` keeps cache hits across relocation only for reviewed source footprints. Changed copied files, unknown recipes or templated values need full identity checks. Recompute the classroom marker after recipe changes (lines 97–108 and 127–134).
- Audit failures on node2 included nontraversable scratch, restrictive umask changing an ELF fixture and a trailing slash in HOME. Check actual launcher, free scratch space, mode and path spelling before changing guards. A subsequent missing `trace_count` was a real test-double regression fixed by `920c3b2`. See lines 441–464.
- Registry lifecycle belongs to the operator for shared runs. Keep namespace, cohort tags, config and layer digests and guest forwards bound to the lock. A reserved alternate port enables an isolated registry without touching a shared service. Port changes invalidate continuation. Shared registry logs alone cannot establish guest identity. See lines 958–975 and 1026–1029.

## Workload and serving evidence

**Build identity.** SCOPE `classification-images-20261114/` preserves A3 and B3 exports, contexts and notices. Helper `1125f06` passed the fresh unprimed two-store comparison in publisherA, subscriberA, publisherB, subscriberB order. Same-role manifests, configs, ordered layers and DiffIDs matched. Indexes and provenance attestations differed. Earlier mapped-UID footprint failures and cached builds are separate evidence. A failed or partial export cannot be claimed from build logs. Use the [image contract](runtime_execution_pipeline.md#br23-workload-image-release). Original evidence at lines 1316–1321 and 1402–1431.

**Classification and authoring.** The `080dd6f` stock MQTT slice processed 120 images. The `7ddb3e0` two-owner retry bound 150 outcomes to native limits and links. Direct Mist `44ec041` and paired `4c15d29` exercise explicit assignments. The local combined pilot `dc4f688` matched all 300 indexed predictions across 60 flowers. It observed 500 millicores and 512 MiB at one kernel sample. The staging and execution locks differed in three source paths and self-digests. Preserve both in SCOPE `classification-images-20261114/local-classification-dc4f688/`. `647c3f7` emitted the typed DSL example and completed 1,500 requests in the 300-second case with 9,000 replayed rows. See lines 1188–1299. Point observations of kernel limits leave continuous enforcement unproved.

**Knative.** Wait for webhook availability before Certificates and verify the actual ingress domain from the publisher. Kubernetes owns its system and flannel namespaces. Knative verifies its own objects. Retained staging must cover the complete software and benchmark image set including pause and queue-proxy while preserving the predecessor view. Keep trust and network guards through continuation. Failed seeds and `7b07530` remain diagnostic evidence. Lines 1322–1401 record exact builds and integration failures.

The warm function on `91cffba` completed 150 at 2.134 Hz against 5 Hz offered. Use `305dec5` per-invocation interpreter setup for the paper. `0e481a6` passed corrected continuation. `6315ca7` completed 1,200 requests across eight publishers. `4c15d29` retained three guests across two hosts for 150 predictions, SCOPE `classification-images-20261114/multiowner-knative-retained-4c15d29/`. These pilots leave the seven-VM gate open.

**R06.** The [SIGNAL pilot](projects/edgeless-signal.md#normal-knative-pilot) on `29e14ae`, invocation `66b3643e-8389-4df9-af2e-a574fc6b1d05`, matched all 32 references and 24 labels. SCOPE `signal-node6-dataonly-6e11c0e75e6dc2f58526bf09123c12b3/` contains `one-fit2-20261115-accepted-review.json` and `knative-signal-29e14ae-20261115/accepted-review.json`. The first fit monitor omitted native children. The second sampled the process scope and matched both fresh prediction processes. The native image pair needed a forced function stop. Normal Knative cleanup passed. The function build recovered from a zero-byte export with a cached install. Cold reproducibility and distribution remain open. See lines 1322–1338 and 1372–1384.

## FAST and CCGRID

**R01.** The seven-VM cloud run `c5e4b3b` completed 6,000 images. `8477397` exercised the two-publisher KubeEdge input shared with R02 Figure 7 (lines 1188–1193). Figure 6’s SCOPE `fast-f06-lat040-cpu100-20261130.myTghhTj/continuum-fast-fig6-resume-inventory-reviewed-dec1.json` SHA-256 `060ecfbe9d0aa87defd6de1743b94f05c642d24d02b3c5f6b654b0b4b5aad9d7` joins 55 hashes to 17 accepted runs, 38 pending cells and three separate held attempts. The 40 ms, one-CPU preparation on `da07450` is offline. Verify zero-delay routing even when no delay rule is expected. Retrospective nominal-demand replay cannot replace prospective selection or clock qualification. See lines 293–304 and 1172–1187.

**R02.** Ten Mist pairs on `00ee05e` delivered 1,500 per pair. The first 31-guest edge-small launch failed during SSH key exchange. Bounded remote creates on `07388f8` passed. Its 89,524,661-byte samples file exceeded a packer cap. Recovery admitted only the exact path, size and digest. A packaging failure is distinct from a workload failure. See lines 403–418.

At `2dac243` the two large shapes each required 51 guests, 84 nominal vCPUs, 64 quota-equivalent CPUs, 84 GiB and 990 directed policies. Three observed 20-core hosts cannot cover this. Hypothetical four-host placement needs 59 cloud or 60 edge-large addresses and includes node4. Node6 and node8 answered SSH and libvirt but lacked normal-user read/write KVM access. Recheck live capacity before allocating. SCOPE `day1-dadeebd-20261126.bPotFQUT/ccgrid-f06-offline-capacity/offline-capacity.json`, lines 327–338 and 850–855.

The Figure 8 offload retry exposed an empty nonnegative one-way trim. Preserve signed raw values and omit unavailable summaries without fabricating zeros. `a0822d7` replayed the four single-repetition inputs, PNG and sidecar byte for byte with qualification exit 2. Inspect SCOPE `ccgrid-f08-development-figure-20261125/figure-replay.tgz` and lines 419–422 and 1154–1171. Check effective policy, clocks, full-quota normalization and loaded A/B identity before sharing measurements.

## Networking and translation

For replay, require actual directional traversal and management bypass. A configured route alone proves neither. Use finite nonce traffic and separate ordinary netperf observations. Preserve the failed obstructed KPN 5G attempts. A private umask left the trace directory inaccessible to the service. `f0baada` passed after the scoped correction and also exercised a supplied pair. The `10cde32` transcontinental case verified cloud delay in both directions and no edge destination netem. Lines 750–757 and 1126–1147 bind the selected KPN, Verizon EVDO and supplied inputs. The Verizon LTE proof on `0897dbc` follows a held run with an extra arrival between snapshots (original plan `8373ad2:docs/rework_kickoff.md` lines 305–313).

Translation staging must distinguish the source index from its trusted linux/amd64 leaf and config. Preserve both identities. Reject unknown indexes. The matched 53-message standard and Verizon LTE comparison replays to JSON SHA-256 `eea4ff58f857fc2f951090e4f9c831d340e8564811cf095679eeb80667ab1dbc`. See lines 1120–1125 for the two arms and limits. Retain the changed duration and replacement model when reporting results.

## Classroom and monitoring

The AL02 seed retained instructor credentials and older packages. Use the verified sanitized donor. Stock Focal producer `8d19e4a` initially failed a package check because deliberately held packages were installed. Check exact Dpkg records. `3369484` verified the current importer, relative backing and two archived profiles offline. SCOPE `course-current-donor-admission-20261201.vlkFH9f7/independent-donor-replay.json`, lines 249–266. Prior account and Docker approvals applied to the two node2 tutorial accounts and scoped inputs only. They authorize no new account or privilege change.

Two account deployments on `729bc67` reused the shared registry. The second showed zero manifest PUTs in the reserved namespace. One checkout had extra old files. On `12cdb93` malformed Focal `tc` JSON prevented reliable rollback readback. The corrected `063e4e4` instructor-assisted pair printed `2.608458e+14` with four ranks across two VMs, 1.57 and 17.14 seconds. Verify exact peer IPs, counters and restored `noqueue` roots in all five lesson namespaces. Twenty observations checked the second allocation. Check the first independently under the current contract. SCOPE `mpi-inputs-db466d9/course-mpi-delay-node2-063e4e4-20261124-yj4z1_j_/preservation-receipt.json`, lines 958–975.

Monitoring on CLI `df4770c` used profile `a0d6cb7`. The four-guest observation and subsequent guarded teardown are separate from retained release proof. SCOPE `monitoring-node3-df4770c-20261125/evidence.tgz`, lines 1148–1153.

## Accepted final runtime matrix

**Historical engineering checkpoint only.** Runtime H `1f1980e1e0b4d5828059f646d768edaaaa611525` passed twelve then-required static gates and thirteen selected groups. The private root is `/mnt/sdc/continuum_migration_evidence/20261027T173000Z-node4`. Use `final-docs-1f1980e1e0b4/final-source-receipt.json` and the exact directory and dual SHA-256 table at lines 1737–1790. Earlier mixed-source development records are at lines 1795–2086.

Verify each group’s `accepted-final-manual.json` and `independent-final-evidence-review.json` against the table. For `qemu_endpoint_image_parity` use both `*-schema-complete.json` variants. All preserve `final_candidate_acceptance:false`.

Read `planned-command.json` and `command-result.json` at each group root except `application_reuse`. That group imported the infrastructure command and result under `phase-01-import/e-files/step-01/` and ran only `step-02/` through `step-05/`.

Keep the original operational and monitoring adapter failures alongside their evidence-only recovery. Some intermediate states were overwritten. Reuse 30→60→60 demonstrated fresh Jobs and final teardown, with sampled Running only. KubeEdge had one skipped size token. Mist censored negative one-way observations. R04 had 100 starts and traces but only 61 END markers. OpenFaaS completed 600 at the exact retained shape with cannot-keep-up spans and offline recovery. These results cannot qualify changed workflows.

## Source retention

The historical dispatcher, phase C/D and planning ledger are retrievable at `b484f120f81c437f29d61b19ff5fec4e3790c58e`. Private copies in `planning-records-b484f120f81c` are bound by lines 2126–2138. Preserve source reachability before considering retirement.

At `da07450` an ordinary no-local clone’s pack shrank by only 650 bytes after repacking while total Git file bytes grew by 174. The historical TFLite blob alone had 16,900,760 logical bytes. Removing working files does not remove reachable history. Remeasure before proposing storage changes. SCOPE `br23-git-storage-final-20261201.lJG1JtZS/git-storage-baseline.json`, lines 323–326.
