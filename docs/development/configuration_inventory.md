# Configuration inventory and removal conditions

## Preserved evidence and refresh requirement

CUT is open. The [release policy](rework_milestone_release_plan.md#2-approved-consolidated-policies) governs approval. The [case manifest](reproduction_inventory.md#br23-projects-and-case-manifest) defines replacements. A path count establishes presence only. Classify every input, prove each retained behavior and check all callers before retiring anything.

**Where to check.** The following records are relative to [SCOPE](rework_release_handoff.md). Early records use the node4 `/mnt/sdb` alias. Verify hashes before use. If a record is unavailable, recover it before acting on that authority.

| Record | Purpose | SHA-256 |
| --- | --- | --- |
| `proposed-paths-knative-and-assets-v2.json` | Exact 419 paths, source pins, targets, rationale and individual cut conditions | `51d429e184836f6abbd32d2fcbbeb9723ebb232fe29d6354ab2e97c76c0dd60d` |
| `proposed-paths-knative-and-assets-v2-approval.json` | Conditional maintainer approval bound to that proposal | `49db74511687923f9fe2e650ab4e4fced120353b972e49e70fb23d64238a8669` |
| `day1-dadeebd-20261126.bPotFQUT/cut-5b11f87/reconciliation.json` | All 430 rows including 11 additional OpenFaaS image-build paths, historical sources and shipped inventory. Addendum `scope-removal-and-storage-3adf7f9/proposed-openfaas-image-build-addendum.json` SHA-256 `6ec4e1b7db2589078300873d12cb54fa10cd5c0cef6abcc2b1658dce4d426e11` | `66f0e41dde7170bbfd8175c84526ca8c45eaaedf12b6eb4afa870724630dec8a` |
| `r12-cut-readiness-8b3de1d-20261201.A7qhNRVc/inventory-readback-da07450.json` | Subsequent readback including three Kata archives and project additions | `e92afb3b17a103e83b70fd0a7ac2e8769e87eec12b0b02746a10b599db549905` |

## Reconciliation at 8373ad2

The 419 paths include 293 absent and 126 still tracked. The 31 exact OpenFaaS paths and 62 historical classification assets (60 ImageNet images, model and labels) are absent. All 11 separate addendum paths are absent. The November 24 OpenFaaS decision included the active consumer cutover. Retain the old identities, historical receipts, acquisition recipes, manifests, checksums and notices. No decision extends to unlisted descendants.

| Tracked v2 rows at that revision | Disposition |
| --- | --- |
| 119 original port paths | Verify each selected replacement against its historical settings and evidence requirements. Recheck even the 14 v2 ports already absent. |
| `input/configuration/legacy_projection.py`, `resource_manager/legacy_execution.py` and both corresponding unit tests | Preserve projection, assignment, phase and authorization envelope behavior and negative coverage until every consumer uses the supported path. |
| Archived INI reader and two replication drivers | Retired after checking callers, active refusals and the [project replacements](reproduction_inventory.md#legacy-workflow-crosswalk). |

The `pending-257.json` population is different. It maps 131 ports (118 still at their original paths and 13 absent) and 126 archives (all absent). `matrix-crosswalk.json` maps 11 of 35 historical rows to selected gates and 24 to historical dispositions. `shipped-yaml.json` and `metadata.json` preserve the original treatments on `862b421`. Of 46 tracked experiment and profile YAMLs, 43 carry proposed treatments. The later additions are the [retained seed](../../configs/experiments/ops-serverless-retained-knative-seed.yaml), [benchmark continuation](../../configs/experiments/ops-serverless-retained-knative.yaml) and [Kubernetes 1.35 Knative profile](../../configs/profiles/software/k8s-knative135.yaml). The first two are operator templates. Count project cases and native manifests separately.

### Driver cut

The archived [model driver](https://github.com/atlarge-research/continuum/blob/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/scripts/replicate_model.py), [paper driver](https://github.com/atlarge-research/continuum/blob/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/scripts/replicate_paper.py) and [INI parser](https://github.com/atlarge-research/continuum/blob/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/legacy/input/configuration/ini_parser.py) match the approved source blobs. By `a3b27729` the paper driver refused OpenFaaS and the parser enforced QEMU and rejected standalone Mist and OpenFaaS. The model driver was unchanged. The YAML CLI rejects INI content before provisioning. The [FAST](../projects/fastcontinuum-2023.md) and [CCGRID](../projects/ccgrid-2023.md) readers cover the selected plots and model from saved measurements.

### Refresh for CUT and freeze

Of 419 v2 paths, 415 are absent (133 ports, 281 archives and one removal). The four projection and execution paths still have consumers. The [classification originals](https://github.com/atlarge-research/continuum/tree/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/configuration) map 76 inputs to 85 FAST and CCGRID cases, including nine shared inputs. The [template](https://github.com/atlarge-research/continuum/blob/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/configuration/template.cfg) maps to the [three YAML templates](../guides/developer_walkthrough.md#plan-two-vms-offline). The [monitoring input](https://github.com/atlarge-research/continuum/blob/6879a42630a9f1d4ea6904c3236d93b5febb3e9f/configuration/tests/qemu/09_kubernetes-nobench.cfg) maps to the [four-guest experiment](../../configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml).

All 41 [Kata input replacements](../projects/kata-isolation.md) retain their catalog identities. Their sources match the [pinned archive](https://github.com/atlarge-research/continuum/tree/0fae5e5226529f0f1d5323c82de143c55677b4b2/configuration/experiment_kata). The [R04 parity YAML](../../configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml) retains the M2 mapping independently of R07.

The [Jammy guest environment](../../configs/profiles/environment/local-qemu-22.04.yaml) brings the example and profile count to 47. Three KubeEdge experiments select it. Reconcile this addition separately from the 43 proposed treatments and three Knative files above.

1. Start from the exact clean tree. Enumerate tracked YAML, YML and CFG files, project catalogs, test and support carriers, JSON fixtures and metadata. Record each source hash, purpose, owner, dependencies and one disposition or explicit reason for exclusion. Include all templates. Redact credentials. Reconcile added, moved, changed and absent paths with the reviewed source blobs.
2. Check topology, host capacity, phase targets, software, benchmark, cache, resume, cleanup and expected outputs against resolved experiments. Distinguish standalone schema checks, compositions, mocked plans, operator-dependent cases and native manifests. Report unvalidated outcomes explicitly. Zero unaccounted paths cannot establish runtime acceptance.
3. Review each conditional row against actual replacement evidence, imports, tests, build and Ansible paths, historical reachability and [CUT criteria](../rework_kickoff.md#integration-and-release). Keep supported behavior tests until equivalent coverage passes. Preserve failures and record the new inventory against its own source.

## Historical coverage

For historical comparisons, read the 35 claims with `git show 676d14597a4bceda29cb269831221a5721c0e377:docs/release_certification_matrix.md`. List all 34 reports, including earlier attempts, with `git ls-tree --name-only 676d145:docs | grep '^release_evidence_'`. Six M1 and three M2 rows plus 21 original cases and five narrower subsets had 21 source-specific passes, 13 historical dispositions and one static-only result. Use the SCOPE crosswalk for mapping only. Its status fields predate the retirement of `P-QEMU-07` and `P-QEMU-07-SW`. Resolve every row before CUT.

The original 21 CFGs at `59c3ce0ef74777aa33941475ced4bf5f283642f3` cover ten QEMU, ten GCP and one AWS case. The 13 historical dispositions were GCP, AWS and two standalone Mist rows. Paired endpoints replace Mist. OpenFaaS passes remain specific to that backend. [Knative needs its own proof](reproduction_inventory.md#knative-serverless-qualification-for-br23). For [post-merge providers](reproduction_inventory.md#deferred-and-historical-dispositions), agree scope, access, cost or capacity, YAML, success checks and actual host or cloud evidence first.

## Historical anchors

The H inventory v15 on `1f1980e1e0b4d5828059f646d768edaaaa611525` covered 359 rows (259 CFGs, 51 YAMLs, 46 carriers, three metadata) and 135 exclusions. `final_configuration_gate_closed:false` remained correct. See [H receipts](rework_release_handoff.md#historical-runtime-checkpoint). Development inventory `3397d14` had 436 rows, 108 exclusions and 217 unvalidated outcomes. SCOPE `configuration-inventory-development-3397d14/evidence.tgz` SHA-256 `48525841d00efc85f236a5446ca228726d0164b02ced49db5941c0a4a7eb92a5`. Earlier exact dispositions and removal hashes remain in `git show 8373ad2:docs/configuration_inventory.md`.

The archived [R03 call_1](https://github.com/atlarge-research/continuum/blob/1f1980e1e0b4d5828059f646d768edaaaa611525/configuration/experiment_control/microbenchmark/qemu/deployment/call_1.cfg) is blob `d0ebc362246cdb35da2fdca6adb9f7067ff0eb90`. Its replacement used strict `ca46e11` evidence and the M2 row. [Kata batch scripts and usage note](https://github.com/atlarge-research/continuum/tree/862b42139564b959596f762fe848b57ddd124c9e/scripts/kata) invoked rejected CFGs and moved shared logs. Their three pins are in the later readback above. Use the supported YAML CLI and per-run results.
