# Development evidence and engineering lessons

Use the [plan](../rework_kickoff.md) for status and the [case manifest](reproduction_inventory.md) for required measurements. Recover the private record before relying on an observation. A missing record leaves the claim open.

**SCOPE** is node4 `/mnt/sdc/matthijs/continuum-br23-scope-20261107.vD7drwN2`. Staged tree IDs identify the tested bytes before commit. Line numbers in this guide refer to the frozen archive at `8373ad2`. For example, open the original WAMR failure with

```sh
git show 8373ad2d64a2d7e4baf3bab9af162589f5d10fb3:docs/rework_release_handoff.md | sed -n '221,228p'
```

## WAMR400 startup hold

On node2, `f32c403` invocation `d7360263-2067-4e73-a158-59de7beb0704` exited one. Replay authenticated 1,098 portable pins, 221 initial attempt-zero bindings across 31 batches and **zero verified terminal completions**. Peak sampled Running was 265. Seeing 400 Pods across all phases proved neither readiness nor completion. Worker `command-0109` found Pod `a37faf77-a52d-4ba9-8b98-9ac9442d4250` Running in CRI at PID 39968. The following `/proc/39968/stat` read failed. Preserve the unknown terminal status and cause.

UID-scoped API and CRI absence and 663 same-boot process absences passed. The other 179 Pods lack original generation evidence. Guest cleanup stays held even though both guest UUIDs, nine seeds, guest pins and owned registry were retired and protected inventory and registry stayed unchanged. Retain stale neighbor observations and require fresh shared-network clearance. SCOPE `r12-wamr-startup400-admission-20261201.OPrsWnrj/native-evidence.tar` SHA-256 `8980cea17a14f8b39f7eb4cc7ae255316b3626311a296b2d7e7a3aa913d5719d`. Lines 221–228 bind the separate terminal and address receipts.

### What changed for the other engines

In these 400-Pod runs crun/Wasmtime and runc/Python grouped up to 24 observations. The held WAMR run grouped at most eight. See the [current WAMR procedure](../projects/wasm-memory.md#wamr-startup-at-400-pods), [collector](../../modules/benchmarks/wasm_memory/runtime.py) and [native rejection tests](../../tests/unit/test_wasm_startup_native.py). Keep each group’s final task census, handler-specific executable, library, shim, sandbox and generation checks, initial Start frames, independent terminal reads and guarded deletion. Job success cannot replace native identity.

Both node2 repeats verified 400 native bindings, 400 completions, 1,200 absent generations and both cleanup layers on two eight-vCPU, 100-GiB Jammy guests (5–37). Neither proves simultaneous occupancy or submission-to-last-start latency.

| Arm and resulting commit | Base and tested tree | Invocation and evidence under SCOPE | Peak sampled Running |
| --- | --- | --- | --- |
| crun/Wasmtime `2b234f4` | `125f5ee` + `3549abd36921570073b2338068a92a03624d100f` | `c532dc53-08ac-472b-afdc-5d2f406a6823`, `r12-wasmtime-startup400-digests-node2-20261215.ndnUbNWD/native-evidence.tar`, SHA-256 `e5fb3a3e9faf237707df5ba7938076d909613d40b80ffaaaf9721e6bec2e9926` | 386 |
| runc/Python `8373ad2` | `2b234f4` + `43154feaf508a6dcfe548cd5576251bd7a630460` | `87c01792-3897-41f0-bffa-295d67fa2221`, `r12-python-startup400-group-node2-20261215.quku8TA1/native-evidence.tar`, SHA-256 `e5ec00e670a95887fdd54d33a5a81a35e001ebe012f1ac161c9c7178316ba932` | 363 |

Wasmtime grouping alone reached 291 bindings. Bounded file reuse plus grouping passed. Python required separate runc readback (207–214). Compare `readback/binding-timing.json` and `readback/readback-terminal.json` within each clock domain.

The [coverage table](../rework_kickoff.md#r12-coverage) also uses SCOPE `r12-cut-readiness-8b3de1d-20261201.A7qhNRVc/readiness-da07450.json`, SHA-256 `cde6ad81cdf81e74fd61629a960aeb67b8a82f0ac2cc5a53bdc6722bd2395ef7`. Both WasmEdge 100-Pod arms lost process visibility after 87 crun and 40 shim bindings. Neither verified terminals or full cleanup (85–89, 179–185). Moving native checks before logs helped Wasmer shim (`45502e9`, 187–192). Verify each engine independently.

## R12 memory and figures

Use the [memory procedure](../projects/wasm-memory.md#memory-windows-and-replay) with its own holds, requests and idle and loaded intervals. Recheck 500 slots and /22 addressing before a 400-Pod case. Match RuntimeClass UID, API membership, pause and application tasks across native passes. Private Metrics Server changes inputs and enables producer attribution. Discrete observations cannot prove continuous coverage.

- Python/runc `bc42400` lacked repeated loaded points for 31 of 100 Pods. The longer `f927849` repeat passed the discrete check. Compare Python and WAMR tables from `125f5ee` (39–43, 343–380, 501–516, 714–722, 758–849). Keep the failed window separate.
- Require worker metrics before baseline. Quarantine entire conflicting timestamp groups, as in the Wasmtime repeat `d325fbd` (233–242, 267–274).
- The [external plot source pinned in the catalog](../../projects/wasm-memory/cases.json) at `e2dc2ef1f0678703e1c1eb92076f15cf36a03f5d` reproduced 90 inputs. Figure 10 excludes three 400-Pod shim zeros from Kubernetes means. Preserve missing density separately. Original units, normalization and repetitions remain uncertain (169–172, 285–288, 1090–1103).

## Columbo and Kata

**R03.** Separate [instrumented builds](../projects/columbo.md) from stock. Match static Pods via file mirror annotation to native CRI UID and owning Node. Keep kube-proxy on its API UID. Missing qualified clocks held `95747df`. Strict `call_1` on `ca46e11` replayed 210 artifacts and six bounded events with cleanup, SCOPE `r03-strict-node3-20261127.Vqxx2Ii8/native-evidence.tar` (744–749). Preserve signed bounds separately from nominal midpoints.

**R04.** [Bracket each operand](../projects/kube_kata_on_continuum.md#optional-resource-metrics-for-r04) on the owner clock. Detect realtime steps and bind boot and process generation. A Jaeger key cannot identify worker time. The `07388f8` API-to-kubelet interval crossed zero despite 100 completions. Preserve ambiguous order (465–483, 63–71).

At 100 ms clock cadence, resource sampling stayed at 45 seconds. Both node2 runs verified 100 completions and shim witnesses, 400 local edges, 500 paired operands and cleanup (45–61). Producer replay cannot establish continuous coverage or global calibration (692–713).

| Tested tree and SCOPE child | Reproduced | Time-bounded | Limit |
| --- | --- | --- | --- |
| `8ebc03388d06362c19c7ab7bd4a276b176a56742`, `r04-clock-100ms-node2-20261215.N79bt8nt` | 36/36 | 35/36 | Baseline CPU window began outside observation. Missing NodeMetrics and SSH timeout in attempt two. OS and Kubernetes exports held. |
| `acbc89b04e04f8d565ea955d10c41a1f1b00eb12`, `r04-clock-100ms-repeat-node2-20261215.G4fLEqr5` | 48/48 | 47/48 | Four exports (1,400 deployment, 800 Kata, 18 OS, 30 Kubernetes rows). Second API-server target-to-scrape order uncertain. Only 29 producer rows inside historical interval. |

**R07.** Verify nested KVM, guest-owned devmapper and reboot on each hypervisor (886–917). The `adc0b52` runc pilot measured eight Pods after warmup. Require CPU coverage through completion (976–980).

Both 1,000-Pod attempts on `49214b7` failed. A 110-slot worker assigned 107 application and three system Pods. Later events matched 893 Pending UIDs. Sequential reads limit attribution. Empty API lists hid 42 and 70 CRI sandboxes plus one and twelve exited containers respectively. Guest cleanup stays held despite successful teardown. Changing to the Wasm profile would change the experiment (311–314, 483–494).

## Provisioning and teardown

- Use `qemu:///system` consistently. The default URI hid surviving domains (`c9c9910`, 1664–1687). Inspect before retrying. Check owner and protected UUIDs on every host. [Fresh admission](../../infrastructure/qemu/qemu.py) refuses existing reclaim candidates. Losing a worker lock leaves remote completion unknown.
- Keep libvirt runtime paths traversable and results private. On node1 the `1b739f1` cache pilot rejected a `0700` parent, then passed cold and warm runs with a `0711` runtime root. See SCOPE `core-cache-relocated-node1-1b739f1-20261123/preservation-receipt.json` (1058). Preserve SSH trust, actual roots and guest bindings on resume. Check launcher, free space, umask and HOME before changing guards (441–464, 1030–1089).
- Verify the actual guest Python and native APT imports on each image. The Focal-targeted interpreter worked on the selected Jammy guest (`f153675`, 1340). The physical host needs independent qualification.
- Verify CDN checksums and actual rescue outcomes. Limit cache relocation to reviewed footprints. Changed copied files, unknown recipes and templates require full identity checks. Recompute classroom markers after recipe changes (97–108, 127–134).
- Operators own shared registries. Bind namespaces, tags, config and layer digests and guest forwards to the lock. Isolate other registries on reserved ports. A port change invalidates continuation (958–975, 1026–1029).

## Workload and serving evidence

**Builds.** Cold classification exports A3/B3 (`1125f06`) matched same-role manifests, configs, ordered layers and DiffIDs. Indexes and attestations differed. Require [actual exports](../architecture/runtime_execution_pipeline.md#br23-workload-image-release), SCOPE `classification-images-20261114/` (1316–1321, 1402–1431). The `dc4f688` local pilot matched 300 predictions but staging and execution locks differed. A point sample cannot prove continuous enforcement (1188–1299).

**R05.** All six authoring checks passed on `647c3f7`. The emitted CLI case completed 1,500 requests in 300 seconds with 9,000 rows replayed. Keep both locks and the three source-path mappings in SCOPE `classification-images-20261114/dsl-647c3f7/` (1278). One-way clocks remain uncalibrated.

**Knative.** Wait for webhooks before Certificates. Check ingress from the publisher. Stage pause and queue-proxy with the entire image set, preserving predecessor, trust and network bindings. A warm function achieved 2.134 Hz of 5 Hz offered. Use per-invocation interpreter setup (`305dec5`) for the paper. Neither the eight-publisher `6315ca7` nor three-guest retained `4c15d29` pilot qualifies seven guests (1322–1401).

**R06.** The [signal pilot](../projects/edgeless-signal.md#normal-knative-pilot) matched 32/32 references and 24 labels. Monitor native children during fit. Forced native stop and cached build recovery remain separate from normal Knative cleanup (`29e14ae`, 1322–1338, 1372–1384).

## FAST and CCGRID

**R01.** Figure 6’s SCOPE `fast-f06-lat040-cpu100-20261130.myTghhTj/continuum-fast-fig6-resume-inventory-reviewed-dec1.json` SHA-256 `060ecfbe9d0aa87defd6de1743b94f05c642d24d02b3c5f6b654b0b4b5aad9d7` binds 17 accepted runs, 38 pending cells and three separate holds. The 40 ms one-CPU preparation is offline. Verify zero-delay routing, prospective demand and clocks (293–304, 1172–1193).

**R02.** Bounded concurrent creates resolved SSH failures on 31 guests. Recover oversize samples only by exact path, size and digest (`07388f8`, 403–418). Each large shape needs 51 guests, 84 vCPUs, 64 quota CPUs, 84 GiB and 990 directed policies. Three 20-core hosts fell short. Recheck KVM access, addresses and capacity (327–338, 850–855).

Figure 8 replay `a0822d7` reproduced files, qualification exit 2. Keep signed values. Leave an empty nonnegative trim unavailable. Verify clock order, full-quota normalization and loaded identities before sharing results (419–422, 1154–1171).

## Networking and translation

Verify directional traversal and management bypass with finite nonce traffic separately from ordinary netperf. Private umask blocked KPN trace access. Preserve failed attempts separately from `f0baada`. Additional arrivals held the first LTE run (750–757, 1126–1147 and `8373ad2:docs/rework_kickoff.md` lines 305–313).

Bind the source image index to its trusted linux/amd64 manifest and config. Both [translation arms](../projects/cellular-network.md#reproduce-the-worked-comparison-offline) used the same maintained model, 53 messages and 530 seconds. The duration differs from the original experiment. Its model and tokenizer identities remain unverified (1120–1125).

## Classroom and monitoring

Use the sanitized donor. AL02 retained credentials. Verify held packages through Dpkg records, relative backing and actual cache reuse. Importer `3369484` passed offline. Previous account and Docker approvals authorize no new accounts or privilege changes (249–266).

The `063e4e4` assisted MPI pair exercised four ranks across two VMs. Check peer IPs, counters and restored `noqueue` roots in five namespaces, and the first allocation independently (958–975). Monitoring `df4770c` with profile `a0d6cb7` demonstrated four guests and guarded teardown. Retained proof remains open (1148–1153).

## Historical runtime checkpoint

Runtime H `1f1980e1e0b4d5828059f646d768edaaaa611525` passed thirteen selected groups with `final_candidate_acceptance:false`. Check node4 `/mnt/sdc/continuum_migration_evidence/20261027T173000Z-node4/final-docs-1f1980e1e0b4/final-source-receipt.json` and both independent hashes per group (1737–1790). Use both `*-schema-complete.json` reviews for endpoint images. In `application_reuse` read the imported command and result under `phase-01-import/e-files/step-01/`. Only `step-02/` through `step-05/` ran anew. Read them directly under the group root. Some adapter failures needed offline recovery. Historical R04 has only 61 END markers. OpenFaaS completed 600 responses with rate shortfalls. Neither qualifies a changed workflow.

## Source retention

Keep the historical dispatcher and planning ledger reachable at `b484f120f81c437f29d61b19ff5fec4e3790c58e` (2126–2138). Repacking `da07450` saved only 650 pack bytes. The reachable TFLite blob alone held 16,900,760 logical bytes. Remeasure before proposing storage changes (323–326).
