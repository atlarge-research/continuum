# BR23 release policy

## 1. Authority and execution order

The [rework plan](rework_kickoff.md) defines scope and dependencies. The [case manifest](reproduction_inventory.md#br23-projects-and-case-manifest) specifies the experiments. `docs/release_certification_matrix.md` owns source-bound factual rows. Use [repository review rules](../AGENTS.md) for each change. An old permission, completed development pilot or policy edit cannot certify a new candidate.

## 2. Approved consolidated policies

- **Scope and removal.** Classify every tracked experiment and profile YAML as shipped, including explicit templates. Account separately for legacy CFGs, project inputs, implementation exclusions and test fixtures. Require one disposition per path and zero unaccounted rows. Use the [exact approval records](configuration_inventory.md#preserved-evidence-and-refresh-requirement). The conditional 419-path v2 list requires per-path replacement, dependency, validation and coverage proof before deletion. The November 24 approval covers the exact 31 OpenFaaS paths and 11 additional image-build paths. Preserve supported behavior tests, sources, attribution and evidence. Review bounded removals independently. Obtain explicit approval for additional paths and material changes to scope.
- **Execution.** Allow one invocation per Unix account per physical host across all base paths. Check every participant. The ordinary CLI refuses same-account QEMU reclaim candidates. Legacy startup can stop verified older guests. Protect retained allocations before fresh work. Resume only on QEMU with the same operator-verified revision, base path, topology and software contract. No cross-commit reuse or software replacement on mutated guests. Parameter-changing sweeps on retained deployments require demonstrated cleanup and idempotence. Keep one benchmark procedure.
- **Ownership.** Run as a normal user. Keep one mutable owner-local cache per runner/host/profile slot. Follow the [cache rules](qemu_cache_contract.md) for valid peers, sidecars and readiness. No privilege escalation, automatic ownership repair or shared writable caches. The one-time migration required prior evidence and numeric metadata preservation. The [scoped account and wrapper retirement](agent_sudo_boundaries.md#completed-migration) followed replacement verification and UID/ACL audit. New administrative actions require separate authority.
- **Evidence.** Keep logs, raw stdout/stderr, metadata, lock/state, benchmark and network artifacts, storage and pruning controls, `latest-result-summary` and indexed or full `latest-result-tail`. Preserve failed attempts and original identities. Do not revive the temporary diagnostic replay runner. Consolidate checkers only with evidence of duplication and coordinated updates to tests, audit, skills and guidance. Retain source freshness checks.
- **Development.** Use normal build and CLI entry points and one relevant safety preflight. Keep authorization, admission, trust, ownership, isolation, source and input identity and real resource limits. Temporary report resealing and per-read permissions are retired. Test proportionately and assess the actual build, run and cleanup. [Testing](operational_testing_strategy.md#agreed-testing-changes)
- **External decisions.** A registry namespace grants no upload rights. Separately approved image uploads may precede acceptance once sources are ready. Verify published digests and cold pulls before merge. Outside the specific maintenance backup below, branch publication, merge, tag and release require the final package and explicit approval. Branch deletion and history rewriting each require separate authority.

## 3. Core versus modules

Keep allocation decisions with the operator and [deterministic planning](rework_plan_stack.md#locked-boundaries) in the framework. The coordinator assigns non-overlapping static MCS guest and base ranges across the shared network through existing records and explicit inputs. Verify ownership, capacity, inventory, ARP and ping before launch. Stop on conflicts. Silent ping alone cannot prove availability. No automatic discovery or pool search. Cloud providers supply their own addresses.

**Maintenance precedes freeze.** After development validation, independently review a checkpoint recording source, diff, status, durable evidence locations and concise resume instructions. Only at that checkpoint is a push of the reviewed implementation branch authorized as a source backup, subject to current user restrictions. Tell the maintainer when node4 is ready. Pause while the maintainer upgrades it from Ubuntu 20.04 to 22.04. Resume only after confirmation. Exercise actual Continuum workflows on the upgraded host and refresh affected evidence before freezing. Physical 24.04 and mixed hosts are deferred. [Separate guest requirements](rework_plan_stack.md#platform-and-teaching-qualifications)

## 4. Factual certification labels

| Label | Evidence boundary |
| --- | --- |
| `core-ready` | Static, parser, unit and runner-contract checks only. |
| `certified` | Exact row met its gate on the recorded source. Check freshness separately. |
| `certified-candidate` | Prior pass requiring a fresh candidate run. |
| `ported-unverified` | Code or configuration lacks full runtime evidence. |
| `historical` | Legacy provenance without a current claim. |
| `deprecated-proposed` | Proposed demotion requiring rationale and approval. |

Require actual VM, cloud or explicitly permitted host evidence for runtime claims. Preserve the [parity backlog](old_main_parity_issue_seed.md) and [pinned old-main inventory check](operational_testing_strategy.md#offline-development). Full historical parity is outside the selected acceptance scope. Status or runner changes never renew old evidence.

## 5. Exact-candidate acceptance

1. After CUT, independent reviews and upgraded-host proof, freeze one clean locally committed candidate with qualified pins. Record HEAD, empty status, `git diff main...HEAD --stat` and `git diff main...HEAD --shortstat`. Keep receipts outside the tree. Run `scripts/test/run_cloud_static_audit.sh --extended` including full Python discovery, documentation paths, claims and matrix, then applicable lint. Resolve required failures. Keep this the latest audit until both passes are verified.
2. Before each physical run verify revision, clean status, live checkout and [normal-user prerequisites](smoke_runner_isolation.md). Complete **two consecutive physical `operational_regression` passes before any other frozen live gate**. Each must produce four fresh JSONs and six successful executions. Inspect `infra_one_vm`, `software_k8s_two_vm`, `network_netperf_two_vm` and all three `benchmark_k8s_resume` entries. Require zero exits, no timeouts, zero failed or unreachable Ansible hosts and actual requested teardown. Confirm [artifact audit coverage](smoke_runner_isolation.md#candidate-evidence) of both passes.
3. Complete every other selected platform, module, monitoring, teaching and research gate, including sweeps and regenerated figures. Protect course and monitoring evidence. Inspect each JSON and result index against raw streams, metadata, lock/state, placement, image and workload identities, benchmark and network artifacts, limitations, guest cleanup and actual teardown or retention. Recover or replace unavailable proof.
4. **Run [retained Knative](reproduction_inventory.md#knative-serverless-qualification-for-br23) last.** Verify the seven-VM node4→node3 placement, 600 exact responses, current run YAML, QCOW2 access, retained bindings and unrelated inventory without broad permission repair.
5. Present the independently reviewed branch delta, inventories with zero gaps, scope and backlog, commands and results, plots, pins, artifact and publication receipts, limitations and post-merge dispositions. Audit largest historical blobs, working-tree size, loose objects, packed history and ordinary clone size. Compare measured savings from packing and historical binary cleanup with the cost to references and evidence. Verify cited sources remain reachable. Request an explicit merge decision.

Any candidate change, including an authorized rewrite, requires a new clean freeze, both operational passes and all other exact-source gates again.
