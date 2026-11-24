# Continuum M1 Milestone Release Notes Draft

This is the historical M1 intermediate-release draft. Use the [Continuum rework plan](rework_kickoff.md) for the replacement release.

## 1. Release Type

This is a draft for an intermediate rework milestone release. It is not a final replacement for the old `main` branch.

The purpose of this milestone is to publish the structured planning-engine rework with a small, evidence-backed local module set and the first certified old-main QEMU parity rows. Any support claim in these notes is limited to rows marked `certified` or `core-ready` in `docs/release_certification_matrix.md`.

## 2. Primary Evidence

Use these documents as the release evidence set:

1. `docs/release_certification_matrix.md`
2. `docs/release_evidence_m1_2026-07-08.md`
3. `docs/release_evidence_qemu_infra_parity_2026-07-08.md`
4. `docs/release_evidence_qemu_k8s_image_2026-07-08.md`
5. `docs/release_evidence_qemu_k8s_nobench_2026-07-08.md`
6. `docs/release_evidence_qemu_kubeedge_software_2026-07-08.md`
7. `docs/release_evidence_qemu_kubeedge_image_2026-07-08.md`
8. `docs/release_evidence_qemu_mist_software_2026-07-08.md`
9. `docs/release_evidence_qemu_mist_image_2026-07-08.md`
10. `docs/release_evidence_qemu_endpoint_software_2026-07-08.md`
11. `docs/release_evidence_qemu_endpoint_image_2026-07-08.md`
12. `docs/release_evidence_qemu_openfaas_software_2026-07-08.md`
13. `docs/release_evidence_qemu_openfaas_image_local_2026-07-08.md`
14. `docs/release_evidence_qemu_openfaas_image_2026-07-08.md`

Before tagging, rerun the commands in section 7. VM-backed evidence may name a clean runtime source commit that precedes final release-documentation commits, but no runtime, config, profile, playbook, wrapper, or runner path may change after that evidence source commit without rerunning the affected wrapper scenario.

Current checkpoint: this evidence predates the normal-user migration and later runtime changes. It is not tag-ready for the current candidate. Preserve dated evidence unchanged and refresh affected runtime rows before claiming current support. Approved scope/gates are in `docs/rework_milestone_release_plan.md`; no merge, push, tag, release or publication is authorized.

## 3. What This Milestone Certifies

This milestone certifies matrix row `M1-CORE`, the structured Continuum core, as `core-ready` for:

1. YAML/profile composition and schema validation,
2. normalized infrastructure, software, and benchmark domains,
3. selector and scope resolution,
4. module registry and dependency/capability validation,
5. planner snapshots and runtime handoff metadata,
6. runtime lock/state/resume contracts,
7. test-runner metadata, success detection, and artifact contracts.

This milestone certifies the following local QEMU/libvirt rows:

| Row | Claim |
| --- | --- |
| `M1-QEMU-INFRA` | Minimal local QEMU cloud-tier VM infrastructure path |
| `M1-QEMU-K8S` | Minimal local QEMU plus Kubernetes software phase |
| `M1-QEMU-NET-SMOKE` | Minimal local QEMU netperf smoke path |
| `M1-QEMU-NET-SUITE` | Dedicated 4g network-validation suite |
| `M1-QEMU-BENCH` | Resumed `qemu + kubernetes + endpoint_runtime + image_classification` benchmark path with teardown evidence |
| `P-QEMU-01` through `P-QEMU-04` | Old-main QEMU infrastructure-only parity rows |
| `P-QEMU-05` | Old-main QEMU Kubernetes image-classification application parity row |
| `P-QEMU-09` | Old-main QEMU Kubernetes no-benchmark parity row |
| `P-QEMU-06-SW` | KubeEdge software-only subset of old-main P-QEMU-06 |
| `P-QEMU-06` | Full KubeEdge image-classification application parity row |
| `P-QEMU-07-SW` | Mist software-only subset of old-main P-QEMU-07 |
| `P-QEMU-07` | Full Mist image-classification application parity row |
| `P-QEMU-08-SW` | Endpoint-runtime software-only subset of old-main P-QEMU-08 |
| `P-QEMU-08` | Full endpoint image/runtime application parity row |
| `P-QEMU-10-SW-LOCAL` | Single-host CPU-capped OpenFaaS software-only subset of old-main P-QEMU-10 |
| `P-QEMU-10-APP-LOCAL` | Single-host CPU-capped OpenFaaS image-classification application subset of old-main P-QEMU-10 |
| `P-QEMU-10` | Exact old-main QEMU OpenFaaS image-classification application parity row |

These rows are certified only for the exact configs, profiles, host context, runtime targets, and limitations recorded in the evidence documents.

## 4. What This Milestone Does Not Certify

Do not describe this milestone as full old-main parity.

The following rows remain unclaimed:

1. GCP rows `P-GCP-01` through `P-GCP-10`,
2. AWS row `P-AWS-01`,
3. bare-metal provider support,
4. broader `kubecontrol`, `kube_kata`, `text_translation`, `stress`, `mem_usage`, `empty`, and `empty_kata` runtime support,
5. a visual frontend,
6. structured experiment database support,
7. a reproducibility-package catalog.

These may be ported, certified, preserved as historical, or deprecated in later milestones.

## 5. Known Limitations

1. QEMU is a provider module, not Continuum core.
2. Full Kubernetes image-classification parity is certified for `P-QEMU-05`; the exact evidence is `docs/release_evidence_qemu_k8s_image_2026-07-08.md`. Full endpoint image/runtime parity is certified for `P-QEMU-08`; the exact evidence is `docs/release_evidence_qemu_endpoint_image_2026-07-08.md`.
3. Full KubeEdge application parity is certified only for `P-QEMU-06`; the exact evidence is `docs/release_evidence_qemu_kubeedge_image_2026-07-08.md`. Full Mist application parity is certified only for `P-QEMU-07`; the exact evidence is `docs/release_evidence_qemu_mist_image_2026-07-08.md`.
4. Evidence for `P-QEMU-10-APP-LOCAL` covers only the single-host CPU-capped OpenFaaS subset; exact parent row `P-QEMU-10` is certified separately in `docs/release_evidence_qemu_openfaas_image_2026-07-08.md`.
5. Cloud-provider rows need YAML profiles, credential/cost documentation, and cloud-backed evidence before they can be release-supported.
6. Cache-backed full application parity rows require an explicitly primed local registry cache for certification. Prime as a Docker-capable normal user via `sh scripts/test/run_smoke_host.sh prime-registry-cache --suite <suite>`.
7. Broader QEMU/OpenFaaS claims beyond the certified exact `P-QEMU-10` config still need their own resource-shape/capacity review and retained evidence.
8. Normal-user prerequisites and the reviewed venv must be verified; retired installed helpers and the old smoke account are not the active procedure.

## 6. User-Facing Wording

Use wording like:

> Continuum M1 is an intermediate rework milestone. It certifies the structured planning core plus a local QEMU/KVM module set and selected old-main QEMU parity rows. See the release certification matrix for exact supported combinations.

Avoid wording like:

1. "Continuum rework fully replaces main",
2. "Continuum supports GCP/AWS on this release",
3. "QEMU core",
4. "All OpenFaaS application parity is certified",
5. "Full QEMU parity is certified",
6. "M1 is the final/full release",
7. "All shipped YAML examples are release-supported".

## 7. Pre-Tag Gate

Run these checks before tagging:

```bash
scripts/test/run_cloud_static_audit.sh
sh scripts/test/run_smoke_host.sh release-artifact-audit
python3 scripts/test/check_release_pretag.py
python3 scripts/test/check_release_claims.py
python3 scripts/test/check_release_matrix.py
python3 scripts/test/check_docs_paths.py
git diff --check
sh scripts/test/setup_agent_host.sh verify
sh scripts/test/run_smoke_host.sh operational_regression
sh scripts/test/run_smoke_host.sh network_validation
sh scripts/test/run_smoke_host.sh qemu_infra_parity
sh scripts/test/run_smoke_host.sh qemu_k8s_image_parity
sh scripts/test/run_smoke_host.sh qemu_k8s_nobench_parity
sh scripts/test/run_smoke_host.sh qemu_kubeedge_software_parity
sh scripts/test/run_smoke_host.sh qemu_kubeedge_image_parity
sh scripts/test/run_smoke_host.sh qemu_mist_software_parity
sh scripts/test/run_smoke_host.sh qemu_mist_image_parity
sh scripts/test/run_smoke_host.sh qemu_endpoint_software_parity
sh scripts/test/run_smoke_host.sh qemu_endpoint_image_parity
```

Keep this order. Run from the live reviewed checkout as the normal user, with explicit retained-root and venv exports from `docs/smoke_runner_isolation.md`. No dedicated-repo sync, wrapper install or root-helper verification is used.

The OpenFaaS rows in section 3 record historical M1 runs. Their original commands and configuration locations are recorded in their evidence documents. Current serverless acceptance uses the selected Knative configuration. [Current acceptance policy](rework_milestone_release_plan.md#5-exact-candidate-acceptance)

The wrapper scenarios above are the VM-backed evidence gate for the active workflows covered by section 3. If runtime, runner, verifier, profile, or playbook code changed after the latest VM-backed evidence snapshot, rerun the affected scenario and refresh the evidence document before tagging. The pre-tag checker also requires the current worktree to be clean and every listed release-evidence document to name a clean VM-evidence source commit. Final release-documentation and release checker commits may follow that source commit; runtime-affecting changes may not. Historical wrapper additions and Kata/shared-runtime changes have no source freshness exemption. Command-list policy is checked once by the required matrix gate; pre-tag readiness checks source/tree/report evidence separately.

## 8. Suggested Next Milestones

These were suggestions from the M1 review. Use the [Continuum rework plan](rework_kickoff.md) for current scope and sequence.

1. Decide exact-resource versus practical-runner claims for any future broader OpenFaaS application claim.
2. Keep GCP/AWS historical rows unclaimed until maintainers nominate exact provider scope, credentials, budget/capacity guardrails, YAML/profile targets, suites, and evidence requirements.
3. Preserve the remaining parity matrix as candidate inventory until the approved complete scope review; do not treat it as an automatic work queue.
