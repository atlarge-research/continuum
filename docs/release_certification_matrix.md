# Continuum release certification matrix

This is a source-bound ledger. `certified` applies only to the exact recorded row, date and source. No BR23 candidate has passed final acceptance. The [plan](rework_kickoff.md) and [policy](rework_milestone_release_plan.md#5-exact-candidate-acceptance) govern current work. The separate [H engineering checkpoint](rework_release_handoff.md#accepted-final-runtime-matrix) and later pilots change none of these statuses.

OpenFaaS and standalone edge-tier Mist paths and suites are retired. Their dated entries carry no current runner or pre-tag obligation. Knative, licensed flower inputs and paired-endpoint Mist require their own evidence. The two CPU-capped P-QEMU-10 subsets cannot stand in for the exact parent.

## 1. Purpose

Require the exact provider-appropriate run and retained proof for each runtime claim. Keep historical and proposed demotion rows in the [parity backlog](old_main_parity_issue_seed.md) until certified. Another terminal disposition requires a coordinated change to the checker, matrix and backlog.

## 2. How To Use This Matrix

Keep the [M1 notes](release_notes_m1_draft.md) synchronized. Record source, runner, command, artifacts and limitations per row. The required matrix check owns release command order and uniqueness. Pre-tag checks still require clean source, matching evidence, host verification and report freshness, with no wrapper or Kata exceptions. Hold tagging on any finding.

## 3. M1 Certified Module-Set Rows

M1 is an intermediate milestone. Its command inventory below is separate from the BR23 freeze sequence. Follow the [host guide](smoke_runner_isolation.md) before live work.

| ID | Claim Boundary | Configs / Suites | Required Evidence | Current Status | Next Action |
| --- | --- | --- | --- | --- | --- |
| M1-CORE | Core parser, planner, selector, registry, runtime handoff, lock/state, and runner metadata are cloud-safe. | `scripts/test/run_cloud_static_audit.sh` | Required gates pass: compile sweep, cloud audit shell syntax check, smoke wrapper shell syntax check, host setup shell syntax check, git diff whitespace check, combined unittest discovery, docs path reference check, public release-claims check, release certification matrix check, configured suite catalog. | `core-ready` | Keep evidence in `docs/release_evidence_m1_2026-07-08.md`; rerun if source changes before publication. |
| M1-QEMU-INFRA | `qemu` provider module can provision a minimal cloud-tier VM and persist infrastructure state. | `configs/experiments/smoke/infra_one_vm.yaml`; suite `smoke`; wrapper scenario `infra_one_vm` | VM is provisioned and reachable; lock/state exist; state reaches infrastructure; teardown/retention behavior matches config. | `certified` | Keep evidence in `docs/release_evidence_m1_2026-07-08.md`; rerun if runtime code changes before publication. |
| M1-QEMU-K8S | `qemu + kubernetes` module set can deploy a minimal Kubernetes software phase. | `configs/experiments/smoke/software_k8s_two_vm.yaml`; suite `smoke`; wrapper scenario `software_k8s_two_vm` | Infrastructure and software phases pass; the Continuum runtime reaches the Kubernetes software phase successfully; lock/state remain consistent. | `certified` | Keep evidence in `docs/release_evidence_m1_2026-07-08.md`; rerun if runtime code changes before publication. |
| M1-QEMU-NET-SMOKE | `qemu` network-emulation path can produce netperf evidence on a minimal cloud/endpoint topology. | `configs/experiments/smoke/network_netperf_two_vm.yaml`; suite `smoke`; wrapper scenario `network_netperf_two_vm` | Netperf artifact exists under the run base path; network profile tolerances pass; lock/state evidence exists. | `certified` | Keep evidence in `docs/release_evidence_m1_2026-07-08.md`; rerun if network runtime or verifier code changes before publication. |
| M1-QEMU-NET-SUITE | Dedicated network-validation suite can validate the 4g profile on the release candidate. | `configs/experiments/network_validation/bench_net_4g.yaml`; suite `network_validation` | Structured netperf NDJSON is validated against latency/throughput tolerances. | `certified` | Keep evidence in `docs/release_evidence_m1_2026-07-08.md`; rerun if network runtime or verifier code changes before publication. |
| M1-QEMU-BENCH | `qemu + kubernetes + endpoint_runtime + image_classification` can resume across infrastructure, software, and application phases and then tear down. | `configs/experiments/benchmark_smoke/01_infra_k8s_three_vm.yaml`; `configs/experiments/benchmark_smoke/02_software_k8s_three_vm.yaml`; `configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml`; suite `benchmark_smoke`; wrapper scenario `benchmark_k8s_resume` | Shared resume contract stays stable; application emits stdout markers and metric artifacts; teardown evidence proves saved QEMU domains are absent when deletion is requested. | `certified` | Keep evidence in `docs/release_evidence_m1_2026-07-08.md`; rerun if runtime code changes before publication. |

Preferred M1 host command sequence:

1. `scripts/test/run_cloud_static_audit.sh`
2. `sh scripts/test/setup_agent_host.sh verify`
3. `sh scripts/test/run_smoke_host.sh operational_regression`
4. `sh scripts/test/run_smoke_host.sh network_validation`
5. `sh scripts/test/run_smoke_host.sh qemu_infra_parity` when certifying old-main QEMU infrastructure parity rows.
6. `sh scripts/test/run_smoke_host.sh qemu_k8s_image_parity` when certifying the Kubernetes image-classification parity row.
7. `sh scripts/test/run_smoke_host.sh qemu_k8s_nobench_parity` when certifying the Kubernetes no-benchmark parity row.
8. `sh scripts/test/run_smoke_host.sh qemu_kubeedge_software_parity` when certifying the KubeEdge software-only subset row.
9. `sh scripts/test/run_smoke_host.sh qemu_kubeedge_image_parity` when certifying the full KubeEdge image-classification parity row.
10. `sh scripts/test/run_smoke_host.sh qemu_endpoint_software_parity` when certifying the endpoint-runtime software-only subset row.
11. `sh scripts/test/run_smoke_host.sh qemu_endpoint_image_parity` when certifying the full endpoint image/runtime parity row.
12. `sh scripts/test/run_smoke_host.sh qemu_kubecontrol_empty_parity` when certifying the Columbo-style kubecontrol module/profile/suite integration row.
13. `sh scripts/test/run_smoke_host.sh qemu_kubecontrol_empty_trace_parity` when certifying the strict Columbo-style kubecontrol control-plane trace row.
14. `sh scripts/test/run_smoke_host.sh qemu_kube_kata_empty_startup_parity` when certifying the local-QEMU Kata startup row.

Before publishing a release candidate from the certification host, also run:

```bash
sh scripts/test/run_smoke_host.sh release-artifact-audit
python3 scripts/test/check_release_pretag.py
python3 scripts/test/check_release_claims.py
```

## 3.5 Post-M1 Research Case-Study Rows

These post-M1 rows record research and education case studies. The existing `M2-*` row IDs preserve evidence references. Each row requires retained runtime evidence for its exact claim. Use the selected case manifest for the replacement release. [Case manifest](reproduction_inventory.md#br23-projects-and-case-manifest)

| ID | Claim Boundary | Configs / Suites | Required Evidence | Current Status | Next Action |
| --- | --- | --- | --- | --- | --- |
| M2-QEMU-KUBECONTROL-EMPTY | Columbo-style local QEMU `kubecontrol` benchmark using the `empty` application and the per-call deployment mode from the [archived `call_1.cfg`](https://github.com/atlarge-research/continuum/blob/1f1980e1e0b4d5828059f646d768edaaaa611525/configuration/experiment_control/microbenchmark/qemu/deployment/call_1.cfg). | `configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml`; suite `qemu_kubecontrol_empty_parity`; wrapper scenario `qemu_kubecontrol_empty_parity` | Retained VM-backed evidence shows `phase_completed = application`, experiment lock/state, kubecontrol cluster readiness, deployment CSV artifacts, benchmark metric manifest for `CLOUD OUTPUT`, and documented Columbo module boundaries in `docs/columbo_on_continuum.md`. The retained image exposes kubelet/app/resource traces but not legacy `apiserver`, `controller-manager`, or `scheduler` trace points. | `certified` | Evidence: `docs/release_evidence_qemu_kubecontrol_empty_2026-07-03.md`. |
| M2-QEMU-KUBECONTROL-TRACE | Full Columbo-style local QEMU `kubecontrol` trace reproduction for the same `empty` application experiment. | `configs/experiments/parity/qemu_kubecontrol_empty/01_kubecontrol_empty_call.yaml`; suite `qemu_kubecontrol_empty_trace_parity`; wrapper scenario `qemu_kubecontrol_empty_trace_parity` | Retained VM-backed evidence shows populated `controller_read_workload (s)`, `controller_unpacked_workload (s)`, `scheduler_read_pod (s)`, `kubelet_pod_received (s)`, `kubelet_applied_sandbox (s)`, and `started_application (s)` columns in both `CLOUD OUTPUT` and benchmark metric artifacts. | `certified` | Evidence: `docs/release_evidence_qemu_kubecontrol_trace_2026-07-06.md`. |
| M2-QEMU-KUBE-KATA-EMPTY | Local QEMU `kube_kata` startup benchmark using `empty_kata`, `kata-qemu`, and `overlayfs`, mapped from `configuration/experiment_kata/1_startup_performance/strong_scalability/node_1_kata_qemu_overlayfs.cfg`. | `configs/experiments/parity/qemu_kube_kata_empty_startup/01_kube_kata_empty_pod.yaml`; suite `qemu_kube_kata_empty_startup_parity`; wrapper scenario `qemu_kube_kata_empty_startup_parity` | Retained VM-backed evidence shows cluster readiness, RuntimeClass installation, guest Kata/containerd setup, Jaeger query readiness, `empty_kata` success, runtime CSVs including `*_dataframe_kata.csv`, benchmark metric manifests for `CLOUD OUTPUT` and `KATA OUTPUT` with at least 100 rows, and cleanup. | `certified` | Evidence: `docs/release_evidence_qemu_kube_kata_empty_2026-07-09.md`. |

## 4. Old-Main Provider And Topology Parity

Cloud rows require an approved provider profile, credentials, cost and cleanup controls and fresh cloud-backed evidence for the precise topology and workload.

| ID | Legacy Row | Old Public Surface | Related Rework YAML / Profile | Status | Certification Action |
| --- | --- | --- | --- | --- | --- |
| P-QEMU-01 | [configuration/tests/qemu/01_infraonly-cloud.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/01_infraonly-cloud.cfg) | QEMU cloud-only infrastructure | `configs/experiments/parity/qemu/01_infraonly_cloud.yaml`; suite `qemu_infra_parity` | `certified` | Evidence: `docs/release_evidence_qemu_infra_parity_2026-07-08.md`. |
| P-QEMU-02 | [configuration/tests/qemu/02_infraonly-edge.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/02_infraonly-edge.cfg) | QEMU edge-only infrastructure | `configs/experiments/parity/qemu/02_infraonly_edge.yaml`; suite `qemu_infra_parity` | `certified` | Evidence: `docs/release_evidence_qemu_infra_parity_2026-07-08.md`. |
| P-QEMU-03 | [configuration/tests/qemu/03_infraonly-endpoint.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/03_infraonly-endpoint.cfg) | QEMU endpoint-only infrastructure | `configs/experiments/parity/qemu/03_infraonly_endpoint.yaml`; suite `qemu_infra_parity` | `certified` | Evidence: `docs/release_evidence_qemu_infra_parity_2026-07-08.md`. |
| P-QEMU-04 | [configuration/tests/qemu/04_infraonly-all.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/04_infraonly-all.cfg) | QEMU cloud/edge/endpoint infrastructure | `configs/experiments/parity/qemu/04_infraonly_all.yaml`; suite `qemu_infra_parity` | `certified` | Evidence: `docs/release_evidence_qemu_infra_parity_2026-07-08.md`. |
| P-QEMU-05 | [configuration/tests/qemu/05_kuberentes-img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/05_kuberentes-img.cfg) | QEMU Kubernetes plus image-classification application with netperf enabled | `configs/experiments/parity/qemu_k8s_image/05_kubernetes_image_classification.yaml`; suite `qemu_k8s_image_parity` | `certified` | Evidence: `docs/release_evidence_qemu_k8s_image_2026-07-08.md`. |
| P-QEMU-06-SW | Subset of [configuration/tests/qemu/06_kubeedge-img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/06_kubeedge-img.cfg) | QEMU KubeEdge software phase on the legacy cloud/edge/endpoint topology, without image-classification application | `configs/experiments/parity/qemu_kubeedge_software/06_kubeedge_software.yaml`; suite `qemu_kubeedge_software_parity` | `certified` | Evidence: `docs/release_evidence_qemu_kubeedge_software_2026-07-08.md`. This does not certify the full P-QEMU-06 application row. |
| P-QEMU-06 | [configuration/tests/qemu/06_kubeedge-img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/06_kubeedge-img.cfg) | QEMU KubeEdge image-classification application path | `configs/experiments/parity/qemu_kubeedge_image/06_kubeedge_image_classification.yaml`; suite `qemu_kubeedge_image_parity` | `certified` | Evidence: `docs/release_evidence_qemu_kubeedge_image_2026-07-08.md`. |
| P-QEMU-07-SW | Subset of [configuration/tests/qemu/07_mist-img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/07_mist-img.cfg) | QEMU Mist software phase on the legacy edge/endpoint topology, without image-classification application | [Pinned historical YAML](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configs/experiments/parity/qemu_mist_software/07_mist_software.yaml); former suite `qemu_mist_software_parity` | `historical` | Standalone edge-tier Mist is retired. This does not certify the full P-QEMU-07 application row. Preserve dated evidence in `docs/release_evidence_qemu_mist_software_2026-07-08.md` and pinned historical inputs; canonical paired endpoint Mist has separate development evidence and acceptance gates. |
| P-QEMU-07 | [configuration/tests/qemu/07_mist-img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/07_mist-img.cfg) | QEMU Mist image-classification application path | [Pinned historical YAML](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configs/experiments/parity/qemu_mist_image/07_mist_image_classification.yaml); former suite `qemu_mist_image_parity` | `historical` | Standalone edge-tier Mist is retired. Preserve dated evidence in `docs/release_evidence_qemu_mist_image_2026-07-08.md` and pinned historical inputs; canonical paired endpoint Mist has separate development evidence and acceptance gates. |
| P-QEMU-08-SW | Subset of [configuration/tests/qemu/08_endpoint_img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/08_endpoint_img.cfg) | QEMU endpoint runtime software phase on the legacy endpoint-only topology, without image-classification application | `configs/experiments/parity/qemu_endpoint_software/08_endpoint_runtime.yaml`; suite `qemu_endpoint_software_parity` | `certified` | Evidence: `docs/release_evidence_qemu_endpoint_software_2026-07-08.md`. This does not certify the full P-QEMU-08 application row. |
| P-QEMU-08 | [configuration/tests/qemu/08_endpoint_img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/qemu/08_endpoint_img.cfg) | QEMU endpoint image/runtime path | `configs/experiments/parity/qemu_endpoint_image/08_endpoint_image_classification.yaml`; suite `qemu_endpoint_image_parity` | `certified` | Evidence: `docs/release_evidence_qemu_endpoint_image_2026-07-08.md`. |
| P-QEMU-09 | `configuration/tests/qemu/09_kubernetes-nobench.cfg` | QEMU Kubernetes plus observability without benchmark; rework profile includes endpoint runtime for endpoint resources | `configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml`; suite `qemu_k8s_nobench_parity` | `certified` | Evidence: `docs/release_evidence_qemu_k8s_nobench_2026-07-08.md`. |
| P-QEMU-10-SW-LOCAL | Subset of `configuration/tests/qemu/10_kubernetes-openfaas.cfg` | QEMU Kubernetes plus OpenFaaS software phase on legacy node counts with cloud VM cores reduced from 6 to 4 for the single-host runner | `configs/experiments/parity/qemu_openfaas_software/10_openfaas_software.yaml`; suite `qemu_openfaas_software_parity` | `certified` | Evidence: `docs/release_evidence_qemu_openfaas_software_2026-07-08.md`. This software-only subset does not certify parent row `P-QEMU-10`; use the separate parent evidence for exact application parity. |
| P-QEMU-10-APP-LOCAL | Subset of `configuration/tests/qemu/10_kubernetes-openfaas.cfg` | QEMU Kubernetes plus OpenFaaS image-classification application on legacy node counts with cloud VM cores reduced from 6 to 4 for the single-host runner | `configs/experiments/parity/qemu_openfaas_image_local/10_openfaas_image_classification_local.yaml`; suite `qemu_openfaas_image_local_parity` | `certified` | Evidence: `docs/release_evidence_qemu_openfaas_image_local_2026-07-08.md`. This remains a single-host CPU-capped subset. |
| P-QEMU-10 | `configuration/tests/qemu/10_kubernetes-openfaas.cfg` | QEMU Kubernetes plus OpenFaaS image-classification application | `configs/experiments/parity/qemu_openfaas_image/10_openfaas_image_classification.yaml`; suite `qemu_openfaas_image_parity` | `certified` | Evidence: `docs/release_evidence_qemu_openfaas_image_2026-07-08.md`. Exact 26 requested vCPU legacy shape passed with retained VM/application evidence on local plus `continuum-smoke@node3` external QEMU capacity. |
| P-GCP-01 | [configuration/tests/gcp/01_infraonly-cloud.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/01_infraonly-cloud.cfg) | GCP cloud-only infrastructure | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for cloud-only infrastructure, credential/cost/prerequisite docs, and fresh cloud-backed evidence. |
| P-GCP-02 | [configuration/tests/gcp/02_infraonly-edge.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/02_infraonly-edge.cfg) | GCP edge-only infrastructure | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for edge-only infrastructure, credential/cost/prerequisite docs, and fresh cloud-backed evidence. |
| P-GCP-03 | [configuration/tests/gcp/03_infraonly-endpoint.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/03_infraonly-endpoint.cfg) | GCP endpoint-only infrastructure | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for endpoint-only infrastructure, credential/cost/prerequisite docs, and fresh cloud-backed evidence. |
| P-GCP-04 | [configuration/tests/gcp/04_infraonly-all.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/04_infraonly-all.cfg) | GCP cloud/edge/endpoint infrastructure | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for cloud/edge/endpoint infrastructure, credential/cost/prerequisite docs, and fresh cloud-backed evidence. |
| P-GCP-05 | [configuration/tests/gcp/05_kuberentes-img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/05_kuberentes-img.cfg) | GCP Kubernetes image/build path | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for Kubernetes image-classification, credential/cost/prerequisite docs, and fresh cloud-backed application evidence. |
| P-GCP-06 | [configuration/tests/gcp/06_kubeedge-img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/06_kubeedge-img.cfg) | GCP KubeEdge image/build path | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for KubeEdge image-classification, credential/cost/prerequisite docs, and fresh cloud-backed application evidence. |
| P-GCP-07 | [configuration/tests/gcp/07_mist-img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/07_mist-img.cfg) | GCP Mist image/build path | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for Mist image-classification, credential/cost/prerequisite docs, and fresh cloud-backed application evidence. |
| P-GCP-08 | [configuration/tests/gcp/08_endpoint_img.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/08_endpoint_img.cfg) | GCP endpoint image/runtime path | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for endpoint image/runtime, credential/cost/prerequisite docs, and fresh cloud-backed application evidence. |
| P-GCP-09 | [configuration/tests/gcp/09_kubernetes-nobench.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/gcp/09_kubernetes-nobench.cfg) | GCP Kubernetes without benchmark | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for Kubernetes without benchmark, credential/cost/prerequisite docs, and fresh cloud-backed evidence. |
| P-GCP-10 | `configuration/tests/gcp/10_kubernetes-openfaas.cfg` | GCP Kubernetes plus OpenFaaS | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add a GCP environment profile for Kubernetes plus OpenFaaS, credential/cost/prerequisite docs, and fresh cloud-backed application evidence. |
| P-AWS-01 | [configuration/tests/aws/01_infraonly-cloud.cfg](https://github.com/atlarge-research/continuum/blob/862b42139564b959596f762fe848b57ddd124c9e/configuration/tests/aws/01_infraonly-cloud.cfg) | AWS cloud-only infrastructure | No YAML environment profile identified | `historical` | Historical and unresolved for M1; keep unclaimed and in `docs/old_main_parity_issue_seed.md`. To certify later, add an AWS environment profile for cloud-only infrastructure, credential/cost/prerequisite docs, and fresh cloud-backed evidence. |

## 5. Module Certification Backlog

These statuses describe historical evidence, including modules since removed. Consult the [retained scope](rework_kickoff.md#retained-module-manifest) for current implementation. Require fresh evidence before extending any listed boundary.

| Module Family | Current Evidence Shape | Status | Required Before Public Claim |
| --- | --- | --- | --- |
| `qemu` provider | Local and multi-host | `certified` for M1 rows, `P-QEMU-01` through `P-QEMU-06` and `P-QEMU-08` through `P-QEMU-10`, `P-QEMU-06-SW`, `P-QEMU-08-SW`, `P-QEMU-10-SW-LOCAL`, and `P-QEMU-10-APP-LOCAL` only | Verify exact placement and cleanup. |
| `gcp` provider | Adapter archived | `historical` | Restore and qualify cloud rows. |
| `aws` provider | Adapter archived | `historical` | Restore and qualify cloud row. |
| `baremetal` provider | Former adapter archived | `ported-unverified` | Restore and obtain host evidence. |
| `kubernetes` | Stock cluster | `certified` for M1 rows, `P-QEMU-05`, `P-QEMU-09`, `P-QEMU-10`, `P-QEMU-10-SW-LOCAL`, and `P-QEMU-10-APP-LOCAL` only | Verify selected cohorts separately. |
| `kubeedge` | Software and workload | `certified` for `P-QEMU-06-SW` and `P-QEMU-06` only | Check version and edge placement. |
| `mist` | Old edge-tier path retired | `historical` | Verify paired endpoints independently. |
| `openfaas` | Retired backend | `certified` for `P-QEMU-10`, `P-QEMU-10-SW-LOCAL`, and `P-QEMU-10-APP-LOCAL` only | Preserve original evidence only. |
| `endpoint_runtime` | Endpoint software | `certified` for M1 benchmark row, `P-QEMU-05`, `P-QEMU-06-SW`, `P-QEMU-08`, `P-QEMU-08-SW`, `P-QEMU-09`, `P-QEMU-10`, `P-QEMU-10-SW-LOCAL`, and `P-QEMU-10-APP-LOCAL` only | Check assigned hosts and workloads. |
| `observability` | Opt-in monitoring | `certified` for `P-QEMU-09` only | Verify services and forwards. |
| `kubecontrol` | Integration and strict trace | `certified` for `M2-QEMU-KUBECONTROL-EMPTY` and `M2-QEMU-KUBECONTROL-TRACE` only | Keep trace proof separate. |
| `kube_kata` | One startup slice | `certified` for `M2-QEMU-KUBE-KATA-EMPTY` only | Requalify each runtime and snapshotter. |
| `image_classification` | Historical inputs | `certified` for M1 benchmark row, `P-QEMU-05`, `P-QEMU-06`, `P-QEMU-08`, and `P-QEMU-10` only | Qualify changed assets and backend. |
| `text_translation` | Maintained model | `ported-unverified` | Verify both R14 arms. |
| `empty` | Control-plane benchmark | `certified` for `M2-QEMU-KUBECONTROL-EMPTY` and `M2-QEMU-KUBECONTROL-TRACE` only | Bind timings to current Pod. |
| `empty_kata` | Kata startup | `certified` for `M2-QEMU-KUBE-KATA-EMPTY` only | Verify traces and cleanup. |
| `stress` | CPU workload | `ported-unverified` | Complete R07 scaling evidence. |
| `mem_usage` | Legacy memory workload | `ported-unverified` | Verify R07 memory protocol. |

## 6. Evidence Record Template

Use this template in release notes or a release-evidence document for every row that moves to `certified`.

| Field | Value |
| --- | --- |
| Matrix row ID |  |
| Git commit |  |
| Tree state | Clean reviewed source tree for candidate certification; record dirty diagnostic runs separately without certification |
| Date | YYYY-MM-DD |
| Command |  |
| Runner context | Normal-user physical host, local shell, or approved cloud runner; include identity, canonical base path and venv |
| Provider / host prerequisites |  |
| Config | Use `N/A` for aggregate evidence covering multiple configs |
| Suite | Use `N/A` for aggregate evidence covering multiple suites |
| Provider profile | Use `N/A` when no single provider profile applies |
| Software profile | Use `N/A` when no single software profile applies |
| Runtime targets | infrastructure, software, application, cleanup |
| Required artifacts checked | lock, state, provider logs, software readiness, benchmark/network outputs |
| Result summary path |  |
| Artifact root |  |
| Limitations |  |
